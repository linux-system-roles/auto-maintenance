#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# (c) 2020 Matt Martz <matt@sivel.net>
# GNU General Public License v3.0+
#     (see https://www.gnu.org/licenses/gpl-3.0.txt)

# Usage:
# lsr-role2collection.py [--namespace COLLECTION_NAMESPACE]
#                        [--collection COLLECTION_NAME]
#                        --src-path COLLECTION_SRC_PATH
#                        --dest-path COLLECTION_DEST_PATH
#                        --role ROLE_NAME
#                        [--subrole-prefix STR]
#                        [--replace-dot STR]
#                        [-h]
# Or
#
# COLLECTION_SRC_PATH=/path/to/{src_owner} \
# COLLECTION_DEST_PATH=/path/to/collections \
# COLLECTION_NAMESPACE=mynamespace \
# COLLECTION_NAME=myname \
# lsr-role2collection.py --role ROLE_NAME
#   ROLE_NAME role must exist in COLLECTION_SRC_PATH
#   Converted collections are placed in COLLECTION_DEST_PATH/ansible_collections/COLLECTION_NAMESPACE/COLLECTION_NAME

import argparse
import ast
import copy
import errno
import fnmatch
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import textwrap
import tokenize
from pathlib import Path
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from shutil import copytree, copy2, copyfile, ignore_patterns, rmtree, which
from operator import itemgetter

ALL_ROLE_DIRS = [
    "action_plugins",
    "defaults",
    "examples",
    "files",
    "filter_plugins",
    "handlers",
    "library",
    "meta",
    "module_utils",
    "tasks",
    "templates",
    "tests",
    "vars",
]

PLAY_KEYS = {
    "gather_facts",
    "handlers",
    "hosts",
    "import_playbook",
    "post_tasks",
    "pre_tasks",
    "roles",
    "tasks",
}

TASK_LIST_KWS = [
    "always",
    "block",
    "handlers",
    "post_tasks",
    "pre_tasks",
    "rescue",
    "tasks",
]

# The names of the directories which hold the task lists of a role - a
# tasks or a handlers dir - as opposed to the trees which may hold
# playbooks, e.g. the tests dir - see LSRTransformer.run
TASK_LIST_DIR_NAMES = ("tasks", "handlers")

# The Ansible keywords which can be the keys of a task, other than the
# action (module) key - e.g. name, when, register - see
# https://docs.ansible.com/ansible/latest/reference_appendices/playbooks_keywords.html
# A module with the same name as a keyword (e.g. library/name.py) cannot be
# called with its bare name in a task anyway - the key would be parsed as
# the keyword, not as the action - so such module names are not eligible
# for the FQCN qualification of the task action keys.  The legacy with_*
# loop keywords (with_items, with_fileglob, etc.) are handled by the
# prefix match in is_task_keyword.
# The keywords are listed statically, so that the converter also runs
# where ansible is not installed: the list holds the YAML keywords of the
# attributes of a task and of a handler of ansible-core, and the
# structural and the legacy keys of a task - always, block,
# local_action, rescue, register, static and throttle.  The keywords
# which identify a play - e.g. hosts, roles, serial, order - are not
# attributes of a task: a key of such a name in a task is parsed as its
# action, so a module of the role with such a name stays qualifiable.
TASK_KEYWORDS = {
    "action",
    "always",
    "any_errors_fatal",
    "args",
    "async",
    "become",
    "become_exe",
    "become_flags",
    "become_method",
    "become_user",
    "block",
    "changed_when",
    "check_mode",
    "collections",
    "connection",
    "debugger",
    "delay",
    "delegate_facts",
    "delegate_to",
    "diff",
    "environment",
    "failed_when",
    "ignore_errors",
    "ignore_unreachable",
    "listen",
    "local_action",
    "loop",
    "loop_control",
    "module_defaults",
    "name",
    "no_log",
    "notify",
    "poll",
    "port",
    "register",
    "remote_user",
    "rescue",
    "retries",
    "run_once",
    "static",
    "tags",
    "throttle",
    "timeout",
    "until",
    "vars",
    "when",
}

# The names of the action and the module plugins of ansible.builtin: a
# plugin of the collection, relocated from a sub-role, with one of these
# names takes over the collection-relative resolution of the bare name
# in the tasks of the main role, so such a name is qualified with
# ansible.builtin there - see _builtin_task_conflicts.  The names are
# listed statically, so that the converter also runs where ansible is
# not installed: the list was generated from ansible-core 2.20.7, by
# resolving every module and action plugin of the ansible package, and
# every plugin_routing redirect of ansible_builtin_runtime.yml, against
# ansible.builtin - a redirected name resolves to a builtin plugin at
# the runtime too, e.g. yum, which redirects to ansible.builtin.dnf;
# the internal ansible test fixture uses_redirected_action, whose
# action redirect resolves to the test collection testns.testcoll, is
# excluded.  ansible.builtin is the stable plugin namespace of
# ansible-core - new plugins are added to the other collections - so
# the list rarely changes.
BUILTIN_PLUGIN_NAMES = frozenset("""
    add_host
    apt
    apt_key
    apt_repository
    assemble
    assert
    async_status
    async_wrapper
    blockinfile
    command
    copy
    cron
    deb822_repository
    debconf
    debug
    dnf
    dnf5
    dpkg_selections
    expect
    fail
    fetch
    file
    find
    gather_facts
    get_url
    getent
    git
    group
    group_by
    hostname
    import_playbook
    import_role
    import_tasks
    include_role
    include_tasks
    include_vars
    iptables
    known_hosts
    lineinfile
    meta
    mount_facts
    normal
    package
    package_facts
    pause
    ping
    pip
    raw
    reboot
    replace
    rpm_key
    script
    service
    service_facts
    set_fact
    set_stats
    setup
    shell
    slurp
    stat
    subversion
    systemd
    systemd_service
    sysvinit
    tempfile
    template
    unarchive
    uri
    user
    validate_argument_spec
    wait_for
    wait_for_connection
    yum
    yum_repository
    """.split())


def is_task_keyword(key):
    """Return True if the given task key is an Ansible keyword (e.g. name,
    when) or a legacy with_* loop keyword, rather than the task action
    (module) key"""
    return key in TASK_KEYWORDS or key.startswith("with_")


EXTRA_SCRIPT = "lsr_role2coll_extra_script"


class LSRException(Exception):
    pass


def get_role_dir(role_path, dirpath):
    dir_pth = Path(dirpath)
    if role_path == dir_pth:
        return None, None
    relpath = dir_pth.relative_to(role_path)
    base_dir = relpath.parts[0]
    if base_dir in ALL_ROLE_DIRS:
        return base_dir, relpath
    return None, None


def get_file_type(item):
    if isinstance(item, dict):
        if "galaxy_info" in item or "dependencies" in item:
            return "meta"
        return "vars"
    elif isinstance(item, list):
        return "tasks"
    else:
        raise LSRException(f"Error: unknown type of file: {item}")


def get_item_type(item, in_playbook=True):
    """Return the type of the item - a play, a block or a task.  A dict
    which holds one of the play keys - e.g. hosts - is a play of a
    playbook when in_playbook is True, the default: the same key in an
    item of a role task list - a tasks or a handlers file, or a tasks
    or handlers directory of the tests tree - is the action key of a
    task which calls a module named like the play key, not a play, so
    the caller passes in_playbook False for the items of a task list,
    and the item is classified as a task, so its module reference is
    qualified - see task_cb."""
    if isinstance(item, dict):
        if in_playbook:
            for key in PLAY_KEYS:
                if key in item:
                    return "play"
        if "block" in item:
            return "block"
        return "task"
    else:
        raise LSRException(f"Error: unknown type of item: {item}")


def _represent_none(representer, data):
    # Ensure None values are represented as the string "null".
    # Otherwise an empty value will be output, which ansible-lint does not like.
    return representer.represent_scalar("tag:yaml.org,2002:null", "null")


class LSRFileTransformerBase(object):
    # we used to try to not deindent comment lines in the Ansible yaml,
    # but this changed the indentation when comments were used in
    # literal strings, which caused test failures - so for now, we
    # have to live with poorly indented Ansible comments . . .
    # INDENT_RE = re.compile(r'^  (?! *#)', flags=re.MULTILINE)
    INDENT_RE = re.compile(r"^  ", flags=re.MULTILINE)
    HEADER_RE = re.compile(r"^(---\n|.*\n---\n)", flags=re.DOTALL)
    FOOTER_RE = re.compile(r"\n([.][.][.]|[.][.][.]\n.*)$", flags=re.DOTALL)

    def __init__(self, filepath, rolename, newrolename, args, in_playbook=True):
        self.filepath = filepath
        self.namespace = args["namespace"]
        self.collection = args["collection"]
        self.prefix = args["prefix"]
        self.subrole_prefix = args["subrole_prefix"]
        self.replace_dot = args["replace_dot"]
        self.rolename_regex = "[{0}.]".format(self.replace_dot)
        self.role_modules = args["role_modules"]
        self.builtin_conflicts = args.get("builtin_conflicts", set())
        # the set of the builtin names which the tasks of the conversion
        # call with their bare name and leave unqualified, shared by the
        # file transformers of the conversion - None when the conversion
        # does not record them - see _record_builtin_usage
        self.builtin_usage = args.get("builtin_usage")
        # whether the tasks of the files of the tree resolve their bare
        # names against the collection by default: the tasks of the
        # roles of the collection do, and so do the tasks of the
        # playbooks copied into the collection tree - of the tests or
        # of the examples - on modern ansible-core, which infers the
        # collection from the location of the tasks, unlike the ones
        # of a playbook copied outside the collection tree, with
        # --tests-dest-path - see _record_builtin_usage
        self.collection_default_search = args.get("collection_default_search", False)
        # the collections keyword of the meta/main.yml of the role
        # whose files are transformed - the search list of the tasks of
        # the role, checked before ansible.builtin when a task has no
        # explicit collections keyword - or None when the role declares
        # none - see _qualified_action_name
        self.role_meta_collections = args.get("role_meta_collections")
        # the extra collection mappings - a dict which maps the
        # collections the converted files reference to the collections
        # the mappings rename them to - see file_replace in
        # role2collection: the action analysis of a task uses the
        # mapped collections - the ones the final YAML searches - see
        # _mapped_collections_list
        self.extra_coll_mapping = args.get("extra_coll_mapping") or {}
        self.src_owner = args["src_owner"]
        self.top_dir = args["top_dir"]
        self.rolename = rolename
        self.newrolename = newrolename
        self.extra_mapping_src_owner = args["extra_mapping_src_owner"]
        self.extra_mapping_src_role = args["extra_mapping_src_role"]
        self.extra_mapping_dest_prefix = args["extra_mapping_dest_prefix"]
        self.extra_mapping_dest_role = args["extra_mapping_dest_role"]
        buf = open(filepath, encoding="utf-8").read()
        self.ruamel_yaml = YAML(typ="rt")
        match = re.search(LSRFileTransformerBase.HEADER_RE, buf)
        if match:
            self.header = match.group(1)
        else:
            self.header = ""
        match = re.search(LSRFileTransformerBase.FOOTER_RE, buf)
        if match:
            self.footer = match.group(1) + "\n"
        else:
            self.footer = ""
        self.ruamel_yaml.default_flow_style = False
        self.ruamel_yaml.preserve_quotes = True
        self.ruamel_yaml.width = 1024
        self.ruamel_data = self.ruamel_yaml.load(buf)
        self.ruamel_yaml.indent(mapping=2, sequence=4, offset=2)
        self.file_type = get_file_type(self.ruamel_data)
        self.outputfile = None
        self.outputstream = sys.stdout
        self.ruamel_yaml.representer.add_representer(type(None), _represent_none)
        # the file holds a playbook - a list of plays - or a task list -
        # a tasks or a handlers file: a key of an item which is a play
        # key - e.g. hosts - is the action key of a task in a task list,
        # not a play - see get_item_type
        self.in_playbook = in_playbook

    def run(self):
        if self.file_type == "vars":
            self.handle_vars(self.ruamel_data)
        elif self.file_type == "meta":
            self.handle_meta(self.ruamel_data)
        else:
            for item in self.ruamel_data:
                self.handle_item(item, in_playbook=self.in_playbook)

    def write(self):
        def xform(thing):
            logging.debug(f"xform thing {thing}")
            if self.file_type == "tasks":
                thing = re.sub(LSRFileTransformerBase.INDENT_RE, "", thing)
            thing = self.header + thing
            if not thing.endswith("\n"):
                thing = thing + "\n"
            thing = thing + self.footer
            return thing

        if self.outputfile:
            outstrm = open(self.outputfile, "w", encoding="utf-8")
        else:
            outstrm = self.outputstream
        self.ruamel_yaml.dump(self.ruamel_data, outstrm, transform=xform)

    def task_cb(self, task, collections=None):
        """subclass will override"""
        pass

    def other_cb(self, item):
        """subclass will override"""
        pass

    def vars_cb(self, item):
        """subclass will override"""
        pass

    def meta_cb(self, item):
        """subclass will override"""
        pass

    def handle_item(self, item, in_playbook=True, collections=None):
        """handle any type of item - call the appropriate handlers.
        in_playbook tells whether the items of the file are the items of
        a playbook or of a role task list - see get_item_type.
        collections is the collections keyword in effect for the item -
        the nearest explicit one of the item and its enclosing items, or
        None when there is none: it is the effective collection search
        order of the tasks of the item - see _qualified_action_name."""
        if isinstance(item, dict) and item.get("collections") is not None:
            collections = item["collections"]
        ans_type = get_item_type(item, in_playbook=in_playbook)
        self.handle_vars(item)
        self.handle_other(item)
        if ans_type == "task":
            self.handle_task(item, collections=collections)
        # the task lists of a play - its tasks, handlers, pre- and
        # post-tasks - hold tasks, not plays: the children are descended
        # into in the task-list mode, so they are classified as tasks -
        # even one which calls a module named like a play key - and
        # their module names are transformed; the play itself keeps the
        # playbook mode of the file - see get_item_type
        self.handle_task_list(
            item,
            in_playbook=in_playbook and ans_type != "play",
            collections=collections,
        )

    def handle_other(self, item):
        """handle properties of Ansible item other than vars and tasks"""
        self.other_cb(item)

    def handle_vars(self, item):
        """handle vars of Ansible item"""
        self.vars_cb(item)

    def handle_meta(self, item):
        """handle meta/main.yml file"""
        self.meta_cb(item)

    def handle_task(self, task, collections=None):
        """handle a single task"""
        self.task_cb(task, collections=collections)

    def handle_task_list(self, item, in_playbook=True, collections=None):
        """item has one or more fields which hold a list of Task objects"""
        for kw in TASK_LIST_KWS:
            if kw in item:
                for task in item[kw]:
                    self.handle_item(
                        task, in_playbook=in_playbook, collections=collections
                    )


def _role_meta_collections(role_path):
    """Return the collections keyword of the meta/main.yml of the role
    at role_path - the search list which Ansible uses for the tasks of
    the role, checking it before ansible.builtin - or None when the
    role has no meta/main.yml, or it declares no collections: the tasks
    of the role then search the collection of the role and
    ansible.builtin - see _qualified_action_name."""
    meta_path = Path(role_path) / "meta" / "main.yml"
    if not meta_path.is_file():
        return None
    try:
        with open(meta_path, encoding="utf-8") as meta_file:
            data = YAML(typ="rt").load(meta_file)
    except (OSError, UnicodeDecodeError, YAMLError) as ex:
        logging.warning(f"Could not read the role metadata {meta_path}: {ex}")
        return None
    if not isinstance(data, dict):
        return None
    collections = data.get("collections")
    if isinstance(collections, str) and collections:
        return collections
    if isinstance(collections, list) and collections:
        return list(collections)
    return None


def get_role_plugin_names(role_path):
    """get the names of the callable plugins of the role at role_path,
    by their source directory: the module names of library/, and the
    standalone action plugin names of action_plugins/.  Both are task
    action keys of the role, and they are both copied to the collection
    plugins - the modules of library/ to plugins/modules/, the action
    plugins of action_plugins/ to plugins/action/ - but they are kept
    apart here, because the same name in both directories is an
    intentional module/action pair only when the same role ships them:
    a module of one role paired with an action plugin of another role
    is a collision, which the per-destination copy check cannot see -
    the two plugins are copied to different directories of the
    collection - see _check_callable_name_pairs.
    returns a dict which maps the plugin directory names to the set()s
    of the plugin names"""
    role_plugin_names = {}
    for plugin_dir in ("library", "action_plugins"):
        plugin_names = set()
        plugin_path = Path(os.path.join(role_path, plugin_dir))
        if plugin_path.is_dir():
            for mod_file in plugin_path.iterdir():
                if mod_file.is_file() and mod_file.stem != "__init__":
                    if plugin_dir == "action_plugins" and mod_file.suffix != ".py":
                        # only a standalone Python plugin of action_plugins/
                        # is an action key - not a data or documentation
                        # file, which may sit in the dir; the library
                        # discovery keeps its own suffix rules
                        continue
                    plugin_names.add(mod_file.stem)
        role_plugin_names[plugin_dir] = plugin_names
    return role_plugin_names


def get_role_modules(role_path):
    """get the modules and the standalone action plugins of the role -
    the plugins of action_plugins/ are copied to plugins/action/ of the
    collection, and a task which uses one of them by its bare name - with
    no matching library module - must be FQCN-qualified too
    returns a set() of module names"""
    plugin_names = get_role_plugin_names(role_path)
    return plugin_names["library"] | plugin_names["action_plugins"]


def get_fqcn_role_modules(src_path, subrole_path=None):
    """get the modules which are eligible for the FQCN qualification of
    the task action keys of the tasks being converted - the modules
    which are guaranteed to be the source of a bare action name at the
    runtime of the legacy role.

    The converter policy: an optional sub-role - a sub-directory of the
    roles/ dir of the role at src_path - may never load, so a bare action
    name in the tasks of the main role - which may resolve to an Ansible
    builtin there - must not be qualified to the plugin of a sub-role
    which may never have been the source of the name.  The tasks of a
    sub-role, on the other hand, run only from within the main role, so
    both its own modules and those of the main role are on its module
    path.  subrole_path is None for the tasks of the main role - the
    modules of the role at src_path only, excluding those of its
    sub-roles; subrole_path is the sub-role of the tasks being converted
    - the modules of that sub-role and those of the main role.

    The returned set includes the modules whose names are Ansible task
    keywords (e.g. library/name.py): such a module cannot be called with
    its bare name as a direct task key - the key would be parsed as the
    keyword, not as the action - so a keyword-named module is excluded
    only when the direct task keys are checked, in task_cb, while it
    remains eligible for the qualification through the value of the
    `action` or `local_action` task keyword, where the first word of the
    value IS the module reference - see qualify_action_module
    returns a set() of module names"""
    if subrole_path is None:
        return get_role_modules(src_path)
    return get_role_modules(subrole_path) | get_role_modules(src_path)


def _builtin_task_conflicts(candidates):
    """Find the given relocated plugin names which are also the name of
    an action or module plugin of ansible.builtin - see
    BUILTIN_PLUGIN_NAMES: a plugin of the collection relocated from a
    sub-role with such a name takes over the collection-relative
    resolution of the bare name in the tasks of the main role."""
    return {name for name in candidates if name in BUILTIN_PLUGIN_NAMES}


def _collection_plugin_names(copied_plugins, collection_dir):
    """get the names of the task action plugins shipped in the
    collection at collection_dir - the names of the files directly
    under its plugins/modules/ and plugins/action/ directories among
    the destinations of copied_plugins: a task of a role of the
    collection resolves its bare action names against the collection
    first, so such a plugin takes over the bare name of a builtin
    plugin with the same name - see _builtin_task_conflicts.
    copied_plugins holds the destinations copied by this conversion -
    see convert_role_plugins - extended with the destinations shipped
    by the other conversions of the collection, which are loaded from
    the plugin ownership state - see _load_plugin_ownership - so that
    the check covers the assembled collection, not only the roles of
    this conversion.
    returns a set() of plugin names"""
    plugin_names = set()
    for dest in copied_plugins:
        try:
            rel = dest.relative_to(collection_dir)
        except ValueError:
            continue
        parts = rel.parts
        if (
            len(parts) == 3
            and parts[0] == "plugins"
            and parts[1] in ("modules", "action")
        ):
            plugin_names.add(Path(parts[2]).stem)
    return plugin_names


def _check_builtin_plugin_names(role_plugin_names, builtin_usage, collisions):
    """Report the plugins of the conversion whose names are the names
    of builtin plugins which the tasks of the roles of the other
    conversions of the collection call with their bare names - see
    builtin_usage.  A task of a role of the collection without an
    explicit collections keyword resolves its bare action names against
    the collection first, so such a plugin would take over the name
    which those roles meant as the builtin, and change their behavior
    with the order in which the release builder converts the roles -
    unlike the tasks of the roles converted after the plugin, which are
    qualified - see _builtin_task_conflicts - the tasks of the roles
    converted before it are already written, so the plugin is rejected,
    and one of the plugins must be renamed.  role_plugin_names maps
    each role name of the conversion to the plugin names its role
    ships, by their source directory - see get_role_plugin_names;
    builtin_usage maps the builtin names to the roles of the other
    conversions which call them with their bare name - see
    _load_plugin_ownership."""
    shipped = set()
    for plugin_names in role_plugin_names.values():
        shipped |= plugin_names["library"] | plugin_names["action_plugins"]
    for name in sorted(shipped & builtin_usage.keys()):
        _report_plugin_collision(
            f"Plugin {name} has the name of an Ansible builtin plugin, which "
            f"the tasks of the role(s) {', '.join(sorted(builtin_usage[name]))} "
            "call with its bare name, and which the plugin of the collection "
            "would take over; one of the plugins must be renamed",
            collisions,
        )


def _check_callable_name_pairs(callable_names, collisions):
    """Report the conflicting callable names across plugins/modules and
    plugins/action of the collection - see get_role_plugin_names.
    callable_names maps each role name of the conversion to the plugin
    names its role ships, by their source directory.  A module and an
    action plugin with the same name form a module/action pair at the
    runtime: the action plugin executes the tasks which call the module
    - a pair shipped by the same role is intentional, and it is
    preserved, but a module of one role paired with an action plugin of
    another role is a collision the per-destination copy check cannot
    see, because the two plugins are copied to different directories of
    the collection: the action plugin would execute the tasks which
    call the module of the other role, which it was not written for -
    the collision is reported, and one of the plugins must be renamed.
    The plugins which several roles ship with the same content are
    shared - see _copy_plugin_file - so a role which shares the module
    or the action plugin of the pair with its owner still ships the
    pair together with it."""
    module_roles = {}
    action_roles = {}
    for role, plugin_names in callable_names.items():
        for name in plugin_names.get("library", ()):
            module_roles.setdefault(name, set()).add(role)
        for name in plugin_names.get("action_plugins", ()):
            action_roles.setdefault(name, set()).add(role)
    for name in sorted(set(module_roles) & set(action_roles)):
        if module_roles[name] & action_roles[name]:
            # at least one role ships both the module and the action
            # plugin - an intentional module/action pair
            continue
        _report_plugin_collision(
            f"Module {name} is shipped by the role(s) "
            f"{', '.join(sorted(module_roles[name]))}, and action plugin "
            f"{name} by the role(s) {', '.join(sorted(action_roles[name]))}"
            " - no role ships both, and the collection would pair the "
            "action plugin with the module of another role; one of the "
            "plugins must be renamed",
            collisions,
        )


class LSRTransformer(object):
    """Transform all of the .yml files in a role or role subdir"""

    def __init__(
        self,
        role_path,
        transformer_args,
        is_role_dir=True,
        role_name=None,
        new_role_name=None,
        file_xfrm_cls=LSRFileTransformerBase,
    ):
        """Create a role transformer.  The user can specify the specific class
        to use for transforming each file, and the extra arguments to pass to the
        constructor of that class
        is_role_dir - if True, role_path is the role directory (with all of the usual role subdirs)
                      if False, just operate on the .yml files found in role_path"""
        self.role_name = role_name
        self.new_role_name = new_role_name
        self.role_path = role_path
        self.is_role_dir = is_role_dir
        self.transformer_args = transformer_args
        self.file_xfrm_cls = file_xfrm_cls
        if self.is_role_dir and not self.role_name:
            self.role_name = os.path.basename(self.role_path)

    def run(self):
        for dirpath, _, filenames in os.walk(self.role_path):
            if dirpath.endswith("/files") or dirpath.endswith("/templates"):
                continue
            if self.is_role_dir:
                role_dir, _ = get_role_dir(self.role_path, dirpath)
                if not role_dir:
                    continue
            for filename in filenames:
                if not filename.endswith(".yml"):
                    continue
                filepath = os.path.join(dirpath, filename)
                logging.debug(f"filepath {filepath}")
                # a playbook file - a list of plays - or a task list
                # file: the whole tree of a tasks or a handlers dir, and
                # any tasks or handlers dir of the tests tree, holds
                # task lists - including the paths nested inside one,
                # like tests/tasks/fixtures, whose basename is not the
                # name of a task list dir; the other trees - e.g. the
                # tests dir, which holds the test playbooks, like
                # tests/play.yml - may hold playbooks - see
                # get_item_type
                in_playbook = not (
                    Path(self.role_path).name in TASK_LIST_DIR_NAMES
                    or any(
                        part in TASK_LIST_DIR_NAMES
                        for part in Path(dirpath).relative_to(self.role_path).parts
                    )
                )
                try:
                    lsrft = self.file_xfrm_cls(
                        filepath,
                        self.role_name,
                        self.new_role_name,
                        self.transformer_args,
                        in_playbook=in_playbook,
                    )
                    lsrft.run()
                    lsrft.write()
                except LSRException as lsrex:
                    logging.debug(f"Could not transform {filepath}: {lsrex}")


# ==============================================================================

ROLE_DIRS = (
    "defaults",
    "files",
    "handlers",
    "meta",
    "tasks",
    "templates",
    "vars",
)

PLUGINS = (
    "action_plugins",
    "become_plugins",
    "cache_plugins",
    "callback_plugins",
    "cliconf_plugins",
    "connection_plugins",
    "doc_fragments",
    "filter_plugins",
    "httpapi_plugins",
    "inventory_plugins",
    "library",
    "lookup_plugins",
    "module_utils",
    "netconf_plugins",
    "shell_plugins",
    "strategy_plugins",
    "terminal_plugins",
    "test_plugins",
    "vars_plugins",
)

# the file names of the plugins which several roles of the collection
# ship as duplicates which are expected and ok - the default of
# --duplicate-plugins: sr_fingerprint.py is shipped by every role, and
# ini_file_python_36.py by the roles which support Python 3.6, all with
# the same content - see _copy_plugin_file
DEFAULT_DUPLICATE_PLUGINS = ("sr_fingerprint.py", "ini_file_python_36.py")

TESTS = ("tests",)

DOCS = (
    "docs",
    "design_docs",
    "examples",
    "README.md",
    "README.html",
    "DCO",
)

TOX = (
    ".flake8",
    ".pre-commit-config.yaml",
    ".pydocstyle",
    ".travis",
    ".travis.yml",
    ".yamllint_defaults.yml",
    ".yamllint.yml",
    ".yamllint.yaml",
    "ansible_pytest_extra_requirements.txt",
    "custom_requirements.txt",
    "molecule",
    "molecule_extra_requirements.txt",
    "pylintrc",
    "pylint_extra_requirements.txt",
    "pytest_extra_requirements.txt",
    "tox.ini",
    "tuned_requirements.txt",
    ".pandoc_template.html5",  # contains smart quotes - ansible-test does not like
)

DO_NOT_COPY = (
    ".github",
    ".gitignore",
    ".lgtm.yml",
    ".tox",
    ".venv",
    "artifacts",
    "run_pylint.py",
    "scripts",
    "semaphore",
    "standard-inventory-qcow2",
    "Vagrantfile",
    "CHANGELOG",
)

ALL_DIRS = ROLE_DIRS + PLUGINS + TESTS + DOCS + DO_NOT_COPY
EXCLUDE_FROM_COPY = (".git", "plans", "vendor")

# Matches an `import` statement - the module paths, with their optional
# ` as alias` parts, separated by commas - the clause list is captured
# as a whole, including the backslash line continuations, so that each
# clause is resolved independently by import_replace - a clause which is
# not an ansible.module_utils module path - e.g. the `os` of
# `import os, ansible.module_utils.util0 as util` - is left unchanged.
# The trailing comment of the statement is captured separately: it is
# not part of the clause list.  The `import` keyword of a from-import
# matches too - its clause list holds names, not dotted module paths,
# which never start with ansible.module_utils., so the statement is
# left unchanged by import_replace - see rewrite_plugin_imports.
# The keyword and the clause list may be separated by any horizontal
# whitespace - spaces or tabs - which is not part of the capture: the
# rewritten import uses a single space - see import_replace
IMPORT_RE = re.compile(
    rb"(\bimport)[ \t]+((?:[^\\\r\n#;]|\\\r?\n)+?)([ \t]*#.*)?(?=[ \t]*(?:;|\r?$))",
    flags=re.M,
)
# An actual ` as alias` part of an import statement, as opposed to a
# trailing comment - even one containing the word `as` - or to any other
# text which may follow the module path on the line - see import_replace
IMPORT_ALIAS_RE = re.compile(rb"\s*as\s+([A-Za-z_][A-Za-z0-9_]*)")
# The import keyword - used to find the start of the import statement
# which holds an aliased import clause, by looking for the keyword
# before the clause on its line: the text between the keyword and the
# clause is the clause list, which holds module paths, commas and
# ` as alias` parts only, so the last keyword before the clause is the
# one of its statement - see _rewrite_alias_scope
IMPORT_KEYWORD_RE = re.compile(rb"\bimport\b")
# Dotted imports only; root imports are handled by _rewrite_root_from_imports.
FROM_RE = re.compile(
    rb"(\bfrom) (ansible\.module_utils\.)(\S+) import (\(*(?:\n|\r\n)?)(\S+)(\s+#.+|.*)$",
    flags=re.M,
)

if os.environ.get("LSR_DEBUG") == "true":
    logging.getLogger().setLevel(logging.DEBUG)
elif os.environ.get("LSR_INFO") == "true":
    logging.getLogger().setLevel(logging.INFO)
else:
    logging.getLogger().setLevel(logging.ERROR)


class LSRFileTransformer(LSRFileTransformerBase):
    """Do the role file transforms - fix role names, add FQCN
    to module names, etc."""

    def convert_rolename(self, rolename, lsr_rolename=None):
        """convert the given rolename to the new name"""
        if rolename.count(".") == 1:
            _src_owner, _rolename_base = rolename.split(".")
        else:
            _src_owner = None
            _rolename_base = rolename
        if not lsr_rolename:
            lsr_rolename = self.src_owner + "." + self.rolename
        logging.debug(f"\ttask role {rolename}")
        new_name = None
        if rolename == lsr_rolename or self.comp_rolenames(rolename, self.rolename):
            new_name = self.prefix + self.newrolename
        elif _rolename_base and _rolename_base in self.extra_mapping_src_role:
            _src_role_index = self.extra_mapping_src_role.index(_rolename_base)
            # --extra-mapping "SRC_OWNER0.SRC_ROLE0:DEST_PREFIX[.]DEST_ROLE1,
            #                  SRC_ROLE1:DEST_PREFIX[.]DEST_ROLE1"
            # current _rolename_base is SRC_ROLE0 and
            #   _src_owner is None or _src_owner is SRC_OWNER0
            # or current _rolename_base is SRC_ROLE1
            if (
                not _src_owner
                or (_src_owner == self.extra_mapping_src_owner[_src_role_index])
                or (
                    not self.extra_mapping_src_owner[_src_role_index]
                    and _src_owner == self.src_owner
                )
            ):
                new_name = "{0}{1}".format(
                    (
                        self.extra_mapping_dest_prefix[_src_role_index]
                        if self.extra_mapping_dest_prefix[_src_role_index]
                        else self.prefix
                    ),
                    self.extra_mapping_dest_role[_src_role_index],
                )
        elif rolename.startswith("{{ role_path }}"):
            match = re.match(r"{{ role_path }}/roles/([\w\d.]+)", rolename)
            if match.group(1).startswith(self.subrole_prefix):
                new_name = self.prefix + match.group(1).replace(".", self.replace_dot)
            else:
                new_name = (
                    self.prefix
                    + self.subrole_prefix
                    + match.group(1).replace(".", self.replace_dot)
                )
        return new_name

    def qualify_module_string(self, val, rm, collections=None):
        """Return the value of an `action` or `local_action` task keyword
        - val - with the name of the role module rm, which is its first
        word, qualified with the collection prefix, preserving the rest
        of the value - the module arguments; return None if the first
        word of val is not rm."""
        tokens = val.split(None, 1)
        if not tokens or tokens[0] != rm:
            return None
        qualified = self._qualified_action_name(rm, collections)
        if len(tokens) > 1:
            return qualified + " " + tokens[1]
        return qualified

    def _mapped_collections_list(self, collections):
        """Return the collections keyword value collections - a string
        or a list - as a list with the extra collection mappings
        applied: the mappings rename the collections which the
        converted files reference - see file_replace in
        role2collection - so the action analysis of a task - the
        qualification of its action names and the recording of its
        bare builtin names - must see the collections which the final
        YAML searches, not the ones the legacy role did: a collection
        which a mapping renames to this collection is searched by the
        tasks which referenced it, as if they had named this collection
        directly.  The emitted collections keyword is not rewritten
        here - only the analysis uses the mapped names - so the
        mappings keep rewriting the converted files as they did."""
        coll_list = [collections] if isinstance(collections, str) else list(collections)
        if self.extra_coll_mapping:
            coll_list = [self.extra_coll_mapping.get(coll, coll) for coll in coll_list]
        return coll_list

    def _qualified_action_name(self, name, collections=None):
        """Return the FQCN of the task action name - the name of a role
        module, or of a builtin plugin which conflicts with a plugin of
        the collection - see builtin_conflicts.  A conflicting name is
        qualified with ansible.builtin for the default collection search
        of the task - a task without an explicit collections keyword
        resolves its bare action names against the collection of its
        role first, so the plugin of the collection would take over the
        bare builtin name - unless the collections of the meta/main.yml
        of the role are the search list of the task: they are checked,
        in their order, before the ansible.builtin fallback - see
        role_meta_collections.  A task with an explicit collections keyword
        searches those collections only - the collection of the role is
        not searched then, so the bare name resolves as it did in the
        legacy role, and it is left unchanged; the list is the search
        order of the task, so the plugin of the collection resolves the
        name first, and the name is qualified with the collection
        prefix, only when the collection is the first of the list -
        when another collection, or ansible.builtin, precedes it, the
        bare name is left unchanged, as the legacy role used it.  The
        collections of the task - and of the meta/main.yml of the role
        - are mapped before the analysis: the extra collection
        mappings rename the collections which the converted files
        reference - see _mapped_collections_list."""
        if name in self.builtin_conflicts:
            if collections is None:
                # no explicit collections keyword of the task or of its
                # enclosing items: the collections of the meta/main.yml
                # of the role - the search list of the tasks of the
                # role - are checked, in their order, before falling
                # back to ansible.builtin - but only for the tasks of
                # the roles of the collection, which search the
                # collection by default: the tasks of a playbook
                # copied outside the collection tree search
                # ansible.builtin only, without the collection - see
                # collection_default_search
                if self.collection_default_search:
                    meta_collections = self.role_meta_collections
                    if meta_collections is not None:
                        # the meta collections are mapped like the ones
                        # of an explicit keyword - see
                        # _mapped_collections_list
                        coll_list = self._mapped_collections_list(meta_collections)
                        if coll_list and coll_list[0] == self.prefix.rstrip("."):
                            # the collection is searched first: its
                            # plugin resolves the name
                            return self.prefix + name
                        if self.prefix.rstrip(".") in coll_list:
                            # another collection is searched before the
                            # collection: the bare name resolves as the
                            # legacy role used it, and it is left bare
                            return name
                        # the collection is not in the meta list: fall
                        # back to ansible.builtin
                # the tasks of a playbook copied outside the
                # collection tree search ansible.builtin only, without
                # the collection, and the playbooks copied into it have
                # no meta collections - the collections keyword of the
                # meta/main.yml of a role applies to its tasks alone -
                # so the conflicting name is qualified with
                # ansible.builtin, the legacy resolution of the
                # playbooks of the role
                return "ansible.builtin." + name
            # the explicit collections of the task are mapped like the
            # meta ones - see _mapped_collections_list
            coll_list = self._mapped_collections_list(collections)
            if coll_list and coll_list[0] == self.prefix.rstrip("."):
                return self.prefix + name
            return name
        return self.prefix + name

    def qualify_action_module(self, task, rm, collections=None):
        """Qualify the name of the role module rm referenced in the value
        of the `action` or `local_action` keyword of the task, which
        holds the module reference, instead of a direct module key like
        `pcp_push:`, in the forms supported by Ansible:
          action: pcp_push src=a dest=b
          local_action: pcp_push src=a dest=b
          action:
            module: pcp_push
            src: a
        The module name is the first word of the value, or of the value
        of its `module` entry for the dict form; only the module name is
        rewritten - the keyword and all the arguments are preserved.  A
        module whose name is an Ansible task keyword is qualified here
        too - the first word of the value is the module reference, not a
        task key - while it is excluded from the direct-key
        qualification in task_cb.  Return True if a value was
        rewritten."""
        for kw in ("action", "local_action"):
            if kw not in task:
                continue
            val = task[kw]
            if isinstance(val, dict):
                # the dict form - deprecated, but supported: the module
                # reference is the value of the `module` entry, whose
                # first word is the module name and the rest are
                # arguments - the other entries of the dict are arguments
                # too
                modval = val.get("module")
                if not isinstance(modval, str):
                    continue
                new_val = self.qualify_module_string(modval, rm, collections)
                if new_val is not None:
                    logging.debug(f"\ttask {kw} module {rm}")
                    # the mapping may be shared with the value of the
                    # keyword of another task through a YAML anchor and
                    # its alias: a task-local copy is mutated, so that
                    # the qualification of this task - which its own
                    # collections keyword may make different from the
                    # one of the other task - cannot change the other
                    # task
                    val = copy.deepcopy(val)
                    val["module"] = new_val
                    task[kw] = val
                    return True
            elif isinstance(val, str):
                # the string form: the first word of the value is the
                # module name, the rest are the arguments
                new_val = self.qualify_module_string(val, rm, collections)
                if new_val is not None:
                    logging.debug(f"\ttask {kw} module {rm}")
                    task[kw] = new_val
                    return True
        return False

    def _record_builtin_usage(self, task, collections):
        """Record the names of the builtin plugins which the task calls
        with their bare name, and which the conversion leaves
        unqualified - see builtin_usage.  A plugin shipped by another
        role of the collection with one of these names would take over
        the resolution of the bare name in this task - a task of a role
        of the collection resolves its bare action names against the
        collection first - so the name is recorded for the conversions
        of the other roles, which reject a plugin with such a name -
        see _check_builtin_plugin_names.  A name is recorded only when
        the collection is in the search order of the task: the tasks of
        the roles of the collection search it by default, and so do the
        tasks of the playbooks copied into the collection tree - of the
        tests or of the examples - on modern ansible-core, which infers
        the collection from the location of the tasks, and a task
        with an explicit collections keyword searches it only when the
        keyword lists it - see _qualified_action_name; the tasks of a
        playbook copied outside the collection tree, with
        --tests-dest-path, search ansible.builtin only by default,
        without their collection - see collection_default_search.  The
        collections of the task are
        mapped before the analysis - see _mapped_collections_list."""
        usage = self.builtin_usage
        if usage is None:
            return
        if collections is not None:
            # the collections of the task are mapped before the
            # analysis - see _mapped_collections_list
            coll_list = self._mapped_collections_list(collections)
            if self.prefix.rstrip(".") not in coll_list:
                return
            # the list is the search order of the task: a plugin of the
            # collection can take the bare name over only when the
            # collection is searched before ansible.builtin, or when
            # ansible.builtin is absent from the list - when
            # ansible.builtin comes first, it resolves the bare name,
            # and the plugin cannot take it over
            if (
                "ansible.builtin"
                in coll_list[: coll_list.index(self.prefix.rstrip("."))]
            ):
                return
        elif not self.collection_default_search:
            return
        # the names which the conversion qualifies - the modules of the
        # role, and the builtin names which conflict with the plugins
        # of the collection - are not recorded: they resolve as the
        # conversion wrote them, whatever the other roles ship
        known = self.role_modules | self.builtin_conflicts
        for key in task:
            if (
                isinstance(key, str)
                and not is_task_keyword(key)
                and key not in known
                and key in BUILTIN_PLUGIN_NAMES
            ):
                usage.add(key)
                logging.debug(f"\tbuiltin task name {key}")
        for kw in ("action", "local_action"):
            # the module reference in the value of the keyword - its
            # first word - is a bare name too - see
            # qualify_action_module
            if kw not in task:
                continue
            val = task[kw]
            if isinstance(val, dict):
                val = val.get("module")
            if not isinstance(val, str):
                continue
            words = val.split(None, 1)
            if words and words[0] not in known and words[0] in BUILTIN_PLUGIN_NAMES:
                usage.add(words[0])
                logging.debug(f"\tbuiltin task name {words[0]}")

    def task_cb(self, task, collections=None):
        """do something with a task item"""
        module_name = None
        role_module_name = None
        is_include_or_import = False
        is_include_vars = False
        mods = ["include_role", "import_role", "include_vars"]
        # add fqcn versions
        mods = mods + ["ansible.builtin." + xx for xx in mods]
        for mod in mods:
            if mod in task:
                module_name = mod
                is_include_or_import = mod.endswith("include_role") or mod.endswith(
                    "import_role"
                )
                is_include_vars = mod.endswith("include_vars")
                break
        if module_name is None:
            for rm in self.role_modules | self.builtin_conflicts:
                # qualify only the task action key, not a task keyword or
                # label - e.g. a sub-role module named `name` must not
                # rename the `name:` label of a task - so the modules
                # whose names are task keywords are excluded from this
                # direct-key check only: their module reference in the
                # value of `action` or `local_action` is still qualified
                # below
                if rm in task and not is_task_keyword(rm):
                    module_name = rm
                    role_module_name = rm
                    break
                # the module can also be referenced in the value of the
                # `action` or `local_action` task keyword, in the forms
                # supported by Ansible - the module name is qualified in
                # place, preserving the keyword and all the arguments -
                # see qualify_action_module
                if self.qualify_action_module(task, rm, collections):
                    break
        if is_include_or_import:
            new_rolename = self.convert_rolename(task[module_name]["name"])
            if new_rolename:
                task[module_name]["name"] = new_rolename
        elif is_include_vars:
            """
            Convert include_vars in the test playbook.
            include_vars: path/to/{src_owner}.ROLENAME/file_or_dir
            or
            include_vars:
              file|dir: path/to/{src_owner}.ROLENAME/file_or_dir
            Note: If the path is relative and not inside a role,
            it will be parsed relative to the playbook.
            To solve it, the relative path is converted to the absolute path.
            """
            _src_owner_match = "/" + self.src_owner + "."
            _src_owner_pattern = r".*/{0}[.](\w+)/([\w\d./]+)".format(self.src_owner)
            if isinstance(task[module_name], dict):
                _key = None
                if (
                    "file" in task[module_name].keys()
                    and _src_owner_match in task[module_name]["file"]
                ):
                    _key = "file"
                elif (
                    "dir" in task[module_name].keys()
                    and _src_owner_match in task[module_name]["dir"]
                ):
                    _key = "dir"
                if _key:
                    _path = task[module_name][_key]
                    _match = re.match(_src_owner_pattern, _path)
                    task[module_name][_key] = (
                        "{0}/ansible_collections/{1}/{2}/roles/{3}/{4}".format(
                            self.top_dir,
                            self.namespace,
                            self.collection,
                            _match.group(1),
                            _match.group(2),
                        )
                    )
            elif (
                isinstance(task[module_name], str)
                and _src_owner_match in task[module_name]
            ):
                _path = task[module_name]
                _match = re.match(_src_owner_pattern, _path)
                task[module_name] = (
                    "{0}/ansible_collections/{1}/{2}/roles/{3}/{4}".format(
                        self.top_dir,
                        self.namespace,
                        self.collection,
                        _match.group(1),
                        _match.group(2),
                    )
                )
        # Special builtin actions above may also need qualification after
        # their arguments have been converted.
        if module_name in self.builtin_conflicts:
            role_module_name = module_name
        if role_module_name:
            logging.debug(f"\ttask role module {role_module_name}")
            qualified = self._qualified_action_name(role_module_name, collections)
            if qualified != role_module_name:
                # assumes task is an orderreddict
                idx = tuple(task).index(role_module_name)
                val = task[role_module_name]
                task.insert(idx, qualified, val)
                del task[role_module_name]
        self._record_builtin_usage(task, collections)

    def other_cb(self, item):
        """do something with the other non-task information in an item
        this is where you will get e.g. the `roles` keyword from a play"""
        self.change_roles(item, "roles")

    def vars_cb(self, item):
        """handle vars of Ansible item, or vars from a vars file"""
        for var in item.get("vars", []):
            logging.debug(f"\tvar = {var}")
            if var == "roletoinclude":
                lsr_rolename = self.src_owner + "." + self.rolename
                if item["vars"][var] == lsr_rolename:
                    item["vars"][var] = self.prefix + self.newrolename
        return

    def meta_cb(self, item):
        """hand a meta/main.yml style file"""
        self.change_roles(item, "dependencies")

    def comp_rolenames(self, name0, name1):
        if name0 == name1:
            return True
        else:
            # self.rolename_regex is default to "[_.]".
            core0 = re.sub(self.rolename_regex, "", name0)
            core1 = re.sub(self.rolename_regex, "", name1)
            return core0 == core1

    def change_roles(self, item, roles_kw):
        """ru_item is an item which may contain a roles or dependencies
        specifier - the roles_kw is either "roles" or "dependencies"
        """
        lsr_rolename = self.src_owner + "." + self.rolename
        for idx, role in enumerate(item.get(roles_kw, [])):
            changed = False
            # role could be
            #   ordereddict([('name', 'linux-system-roles.ROLENAME')])
            # or
            #   'linux-system-roles.ROLENAME'
            if isinstance(role, dict):
                if "name" in role:
                    key = "name"
                else:
                    key = "role"
                new_rolename = self.convert_rolename(role[key], lsr_rolename)
                if new_rolename:
                    role[key] = new_rolename
                    changed = True
            else:
                new_rolename = self.convert_rolename(role, lsr_rolename)
                if new_rolename:
                    role = new_rolename
                    changed = True
            if changed:
                item[roles_kw][idx] = role

    def write(self):
        """assume we are operating on files already copied to the dest dir,
        so write file in-place"""
        self.outputfile = self.filepath
        super().write()


def lsr_copyleaf(src, dest, symlinks=True, ignore=None):
    if src.is_symlink() and symlinks:
        # symlinks=True --> symlink in dest
        copyfile(src, dest, follow_symlinks=(not symlinks))
    elif src.is_dir():
        # symlinks=True --> symlink in dest
        # symlinks=False --> copy in dest
        copytree(src, dest, symlinks=symlinks, ignore=ignore)
    else:
        copyfile(src, dest)


# Once python 3.8 is available in Travis CI,
# replace lsr_copytree with shutil.copytree with dirs_exist_ok=True.
def lsr_copytree(src, dest, symlinks=True, dirs_exist_ok=False, ignore=None):
    if dest.exists():
        if dest.is_dir():
            for sr in src.iterdir():
                subsrc = src / sr.name
                subdest = dest / sr.name
                if ignore:
                    if sr.name != ignore:
                        if subsrc.is_dir():
                            if subdest.exists() and dirs_exist_ok:
                                rmtree(subdest)
                            lsr_copytree(
                                subsrc,
                                subdest,
                                symlinks=symlinks,
                                ignore=ignore,
                                dirs_exist_ok=True,
                            )
                        else:
                            if subdest.exists() and dirs_exist_ok:
                                subdest.unlink()
                            lsr_copyleaf(
                                subsrc, subdest, symlinks=symlinks, ignore=ignore
                            )
                else:
                    if subsrc.is_dir():
                        if subdest.exists() and dirs_exist_ok:
                            rmtree(subdest)
                        lsr_copytree(
                            subsrc,
                            subdest,
                            symlinks=symlinks,
                            dirs_exist_ok=dirs_exist_ok,
                        )
                    else:
                        if (subdest.exists() or subdest.is_symlink()) and dirs_exist_ok:
                            subdest.unlink()
                        # symlinks=False --> copy in dest
                        copy2(subsrc, subdest, follow_symlinks=(not symlinks))
        else:
            if dest.exists() and dirs_exist_ok:
                dest.unlink()
            lsr_copyleaf(src, dest, symlinks=symlinks, ignore=ignore)
    else:
        lsr_copyleaf(src, dest, symlinks=symlinks, ignore=ignore)


def dir_to_plugin(v):
    if v[-8:] == "_plugins":
        return v[:-8]
    elif v == "library":
        return "modules"
    return v


def file_replace(path, find, replace, file_patterns):
    """
    Replace a pattern `find` with `replace` in the files that match
    `file_patterns` under `path`.
    """
    for root, dirs, files in os.walk(os.path.abspath(path)):
        for file_pattern in file_patterns:
            for filename in fnmatch.filter(files, file_pattern):
                filepath = os.path.join(root, filename)
                with open(filepath, encoding="utf-8") as f:
                    s = f.read()
                s = re.sub(find, replace, s)
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(s)


def copy_tree_with_replace(
    src_path,
    dest_path,
    role,
    new_role,
    TUPLE,
    transformer_args,
    isrole=True,
    ignoreme=None,
    symlinks=True,
    in_collection=None,
):
    """
    1. Copy files and dirs in the dir to
       DEST_PATH/ansible_collections/NAMESPACE/COLLECTION/roles/ROLE/dir
       or
       DEST_PATH/ansible_collections/NAMESPACE/COLLECTION/dir/ROLE.
    2. Parse the source tree to look for task_roles
    3. Replace the task_roles with FQCN
    """
    for dirname in TUPLE:
        src = src_path / dirname
        if src.is_dir():
            if isrole:
                dest = dest_path / "roles" / new_role / dirname
            else:
                dest = dest_path / dirname / new_role
            logging.info(f"Copying role {src} to {dest}")
            if ignoreme:
                lsr_copytree(
                    src,
                    dest,
                    ignore=ignore_patterns(*ignoreme),
                    symlinks=symlinks,
                    dirs_exist_ok=True,
                )
            else:
                lsr_copytree(src, dest, symlinks=symlinks, dirs_exist_ok=True)
            # the tasks of the trees copied into the collection tree -
            # the roles of the collection, and the tests copied into
            # it - resolve their bare names against the collection by
            # default: modern ansible-core infers the collection from
            # the location of the tasks, so a plugin of the collection
            # with the name of a builtin takes over the bare builtin
            # name in such tasks, and the file transformer records
            # their bare builtin names - see collection_default_search
            # and _record_builtin_usage - unlike the tasks of a
            # playbook copied outside the collection tree, with
            # --tests-dest-path, which search ansible.builtin only;
            # the rest of the args - in particular the set the names
            # are recorded into - is shared with the other trees of
            # the conversion
            if in_collection is None:
                in_collection = isrole
            xfrm_args = dict(transformer_args)
            xfrm_args["collection_default_search"] = in_collection
            if not isrole:
                # the collections keyword of the meta/main.yml of the
                # role applies to the tasks of the role alone - the
                # playbooks of its tests do not inherit it - see
                # role_meta_collections
                xfrm_args["role_meta_collections"] = None
            lsrxfrm = LSRTransformer(
                dest, xfrm_args, False, role, new_role, LSRFileTransformer
            )
            lsrxfrm.run()


def _module_utils_dest(src_module_utils, rel, dest_module_utils, new_role):
    """Return the destination, under the collection module_utils dir
    dest_module_utils, of the module_utils file or directory at rel - a
    path relative to the module_utils dir src_module_utils of the role
    being converted, whose name in the collection is new_role: a utility
    file directly in the module_utils dir of the role is relocated to
    the role-specific directory plugins/module_utils/NEW_ROLE, while a
    sub-directory of module_utils - and the nested paths inside it, like
    pkg/helper.py - is copied as it is, to
    plugins/module_utils/pkg/helper.py, which is shared by the roles of
    the collection.  This is the layout decision of
    convert_role_plugins, used by the symlink target relocation - see
    _relocated_link_target - and by the conversion of the symlinks in
    the tests plugin directories - see convert_tests_plugin_symlinks."""
    if len(rel.parts) == 1 and not (src_module_utils / rel).is_dir():
        # a utility file directly in module_utils - relocated under
        # plugins/module_utils/NEW_ROLE
        return dest_module_utils / new_role / rel
    # a sub-directory of module_utils, or a nested path inside it -
    # copied as it is, shared by the roles of the collection
    return dest_module_utils / rel


def convert_tests_plugin_symlinks(
    tests_path, new_role, dest_path, src_path, role_names=None
):
    """Relocate links using the source test location and the target role."""
    if not tests_path.exists():
        return
    if role_names is None:
        role_names = {src_path: new_role}
    plugin_sources = {
        Path(os.path.abspath(role_path / plugin)): (plugin, role_name)
        for role_path, role_name in role_names.items()
        for plugin in PLUGINS
    }

    for plugin_dir_name in PLUGINS:
        plugin_test_dir = tests_path / plugin_dir_name
        if not plugin_test_dir.is_dir() or plugin_test_dir.is_symlink():
            continue

        for item in plugin_test_dir.iterdir():
            if not item.is_symlink():
                continue
            source_parent = src_path / "tests" / plugin_dir_name
            source_target = source_parent / os.readlink(item)
            target, source_dir = _find_source_root(source_target, plugin_sources)
            if source_dir is None:
                continue
            plugin, target_role = plugin_sources[source_dir]
            rel = target.relative_to(source_dir)
            dest_plugin = dest_path / "plugins" / dir_to_plugin(plugin)
            if plugin == "module_utils":
                new_target = _module_utils_dest(
                    source_dir, rel, dest_plugin, target_role
                )
            else:
                new_target = dest_plugin / rel
            if new_target.exists():
                rel_path = os.path.relpath(new_target, item.parent)
                logging.info(f"Converting symlink {item} to point to {rel_path}")
                item.unlink()
                item.symlink_to(rel_path)


def _abspath_dots_after_symlinks(path):
    """Return the absolute path of path, with the parent-directory
    components - '..' - evaluated against the symlink components which
    precede them: unlike os.path.abspath, which collapses the '..'
    lexically, before any symlink is resolved, a '..' which follows a
    symlink component applies to the directory the symlink resolves to,
    not to the directory which holds the link.  A symlink component
    which no '..' follows is left lexical - the path of a link to a
    copied alias is preserved, so only a target which traverses a
    symlink resolves according to the symlink destination - see
    _find_source_root."""
    path = os.fspath(path)
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    parts = [part for part in path.split(os.sep) if part not in ("", ".")]
    # the index of the last parent-directory component: the symlink
    # components at and after it are left lexical
    last_dot = -1
    for index, part in enumerate(parts):
        if part == "..":
            last_dot = index
    resolved = []
    for index, part in enumerate(parts):
        if part == "..":
            if resolved:
                resolved.pop()
            continue
        resolved.append(part)
        if index >= last_dot:
            continue
        # a '..' follows the component: resolve the symlink, so that
        # the '..' applies to its target - a chain of links is followed,
        # and a component which does not exist ends the resolution
        link = os.sep + os.sep.join(resolved)
        for _ in range(40):
            if not os.path.islink(link):
                break
            target = os.readlink(link)
            if os.path.isabs(target):
                resolved = [
                    part for part in target.split(os.sep) if part not in ("", ".")
                ]
            else:
                resolved.pop()
                resolved.extend(
                    part for part in target.split(os.sep) if part not in ("", ".")
                )
            link = os.sep + os.sep.join(resolved)
    return os.sep + os.sep.join(resolved)


def _find_source_root(source_target, roots):
    """Prefer the lexical target so links to copied links stay intact:
    the parent-directory components of the target are evaluated after
    its symlink components - a '..' after a symlink applies to the
    directory the symlink resolves to - while a symlink which no '..'
    follows keeps its lexical path - see _abspath_dots_after_symlinks.
    The roots may be the paths of the source roles as they were given -
    e.g. a role of a source tree whose entries are symlinks to the role
    checkouts - so a target whose symlinks were resolved does not match
    them: the purely lexical target - whose '..' components are
    collapsed against the paths of the links, not against their
    destinations - is tried too, and the fully resolved target last -
    see the resolve below."""
    for target in (
        Path(_abspath_dots_after_symlinks(source_target)),
        Path(os.path.abspath(source_target)),
    ):
        for root in (target, *target.parents):
            if root in roots:
                return target, root
    try:
        target = source_target.resolve(strict=True)
    except (OSError, RuntimeError):
        return None, None
    for root in (target, *target.parents):
        if root in roots:
            return target, root
    return None, None


def _plugin_files_same(src, dest):
    """Return True if src and dest are the same file or have the same
    content: two symlinks are the same plugin if the dest link is the
    planned link - the link with the same target as src; a symlink is
    never the same file as a regular file - in
    particular, a regular src is copied over a symlink dest, even when
    the symlink points at src itself, so that the collection holds a
    regular file and not a symlink to a file outside the collection -
    see _copy_plugin_file, which does not use this comparison for a
    symlink src whose target is relocated: the dest link then points to
    the relocated collection target, which resolves to the copy of the
    target inside the collection, not to the source file the src link
    resolves to, so the dest link is compared with the planned
    relocated target directly - see _relocated_link_target."""
    if src.is_symlink() != dest.is_symlink():
        # one of src and dest is a symlink, the other one is a regular
        # file: they are not the same file
        return False
    if src.is_symlink():
        # both are symlinks - the same plugin if the dest link is the
        # planned link: the link which the copy would create, with the
        # same target as the src link - not if they resolve to the same
        # file: the src link resolves to the file of the source
        # checkout, and the dest link to the copy of the target inside
        # the collection, which are two different files even when the
        # links themselves are the same - see _copy_plugin_file; the
        # implementations of the links are compared through their
        # targets - the regular files, with the content check below -
        # and their rewritten output, by the import rewriting - see
        # rewrite_plugin_imports - so a link is accepted only when its
        # implementation and its output match the ones on the disk
        try:
            return os.path.normpath(os.readlink(src)) == os.path.normpath(
                os.readlink(dest)
            )
        except OSError:
            return False
    try:
        return src.read_bytes() == dest.read_bytes()
    except OSError:
        return False


def _dest_entry_owner(dest, copied_plugins):
    """Return the name of the role which the existing entry at dest was
    copied from during this conversion, or None if it was not copied
    during this conversion - it is left over from a previous conversion
    of the collection.  A file or a symlink is recorded in
    copied_plugins when it is copied - see _copy_plugin_file; a
    directory is not recorded, but it was copied during this conversion
    if any of the entries in it was."""
    if dest.is_dir() and not dest.is_symlink():
        for item in sorted(dest.rglob("*")):
            if item in copied_plugins:
                return copied_plugins[item]
        return None
    return copied_plugins.get(dest)


def _report_plugin_collision(message, collisions):
    logging.error(message)
    if collisions is not None:
        collisions.append(message)


def _prepare_plugin_directory(src, dest, copied_plugins, src_role, collisions):
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        return _replace_dest_entry(dest, src, copied_plugins, src_role, collisions)
    return True


def _replace_dest_entry(dest, src, copied_plugins, src_role, collisions):
    """Replace the existing entry at dest, which cannot hold the plugin
    src - a file or a symlink at dest where src is a directory, or a
    directory at dest where src is a file or a symlink; two real
    directories are merged instead - see _copy_plugin_tree.  The entry
    is replaced only if it was not copied from a role of this
    conversion - it is left over from a previous conversion of the
    collection, and it is removed as for a stale file - see
    _copy_plugin_file; otherwise the collision is reported, the existing
    entry is kept, and src is skipped - one of the plugins must be
    renamed.  Return True if the entry was removed, False if it was
    kept."""
    prev_role = _dest_entry_owner(dest, copied_plugins)
    if prev_role is not None:
        src_kind = "directory" if src.is_dir() and not src.is_symlink() else "file"
        dest_kind = "directory" if dest.is_dir() and not dest.is_symlink() else "file"
        # a plugin conflict - reported at the error level, so that it is
        # visible at the default CLI log level too
        _report_plugin_collision(
            f"Plugin {dest} was copied from role {prev_role}, and plugin "
            f"{src} from role {src_role} has the same name but is a "
            f"{src_kind}, not a {dest_kind} - skipping {src}; one of the "
            "plugins must be renamed",
            collisions,
        )
        return False
    if dest.is_dir() and not dest.is_symlink():
        rmtree(dest)
    else:
        dest.unlink()
    return True


def _relocated_link_target(src_link, dest_link, relocate):
    """Relocate a link to any converted plugin - a utility file of the
    module_utils of a role, relocated to its role-specific directory of
    the collection, or a plugin of one of the other mapped plugin
    directories - library, action_plugins, etc. - relocated to its
    plugin directory of the collection, shared by the roles - using the
    layout of the role which supplies the target of the link.
    The roots of the roles of the conversion other than the role of the
    link are searched for the module_utils targets alone: a link to a
    plugin of another role - a plugin of its library, action_plugins,
    ... - is rejected by the copy of the plugins - see
    _copy_plugin_file."""
    source_roots, dest_base = relocate
    target_src, src_base = _find_source_root(
        src_link.parent / os.readlink(src_link), source_roots
    )
    if src_base is None:
        return None
    rel = target_src.relative_to(src_base)
    plugin, target_role = source_roots[src_base]
    if plugin == "module_utils":
        target_dest = _module_utils_dest(src_base, rel, dest_base, target_role)
    else:
        # the plugins of the other source directories are copied to
        # their mapped plugin directories of the collection, which are
        # shared by the roles - see convert_role_plugins
        target_dest = dest_base.parent / dir_to_plugin(plugin) / rel
    return os.path.relpath(target_dest, dest_link.parent)


def _resolved_plugin_link(src_link):
    """Return the regular file which the plugin symlink src_link points
    at, or None when the link points at no regular file - it dangles,
    it loops, or it points at a directory, which cannot be read as a
    file - see _copy_plugin_file.
    A plugin of a role may be a link to a file outside the plugin
    directories of the roles of the conversion - e.g. a module of a
    sub-role linked to the plugins directory of its repository, which
    holds the collection layout of the upstream repository the role is
    vendored from: the collection must hold the real file the link
    points at, not a link which points outside the collection, and
    which ansible-test rejects in the plugins directory of a
    collection - so the copy of the plugin follows the link - see
    _copy_plugin_file."""
    try:
        target = src_link.resolve(strict=True)
    except (OSError, RuntimeError):
        # a link which dangles, or which loops
        return None
    if target.is_file():
        return target
    return None


def _copy_plugin_file(
    src, dest, copied_plugins, src_role, relocate, collisions, duplicate_plugins=None
):
    """Copy the plugin file src to dest.
    copied_plugins is a dict which maps the destination plugin files copied
    so far to the names of the roles they were copied from - it is used to
    detect collisions between plugins with the same name but different
    content, copied from different roles (the main role or a sub-role)
    during this conversion.
    A file or a directory at dest left over from a previous conversion of
    this collection is overwritten, so that converting an updated role
    works - a directory at dest, which cannot hold the file or the
    symlink src, is removed only if it was not copied from a role of
    this conversion - see _replace_dest_entry; a regular src is copied
    over a symlink dest - it is not the same file as it, even when the
    symlink points at src itself - see _plugin_files_same - so that the
    collection is self-contained.
    relocate - the source plugin roots - the plugin directories of the
    roles of the conversion, mapped to their plugin names and collection
    role names - and the destination module_utils directory; a symlink
    into a source plugin root is created at dest with
    its target rewritten to the relocated location of the target, so that
    the link does not dangle after the relocation - see
    _relocated_link_target.  A symlink whose target is a plugin of
    another role of the conversion - a plugin of its library,
    action_plugins, ... - is rejected: a role must not link to the
    plugins of another role of the collection - only a link into the
    module_utils of another role is accepted, as the supported way to
    share code.  An already present symlink at dest is
    accepted only if it points to that relocated location, which it is
    compared with directly - it resolves to the copy of the target
    inside the collection, not to the source file the src link resolves
    to, so it cannot be compared through the files they resolve to: a
    symlink left over from a previous conversion of this collection,
    which points into the source checkout, is relocated too - the import
    rewriting does not necessarily replace it, as it writes a plugin
    file only when its content changes - see _write_plugin_bytes.
    A symlink whose target is outside the source plugin roots - e.g. a
    module of a sub-role linked to the plugins directory of its
    repository, which is not one of the legacy plugin directories of
    the roles - is copied as the real file it points at, so that the
    collection holds no link which points outside it, which ansible-test
    rejects in the plugins directory of a collection - see
    _resolved_plugin_link: the name of the shipped plugin stays the
    name of the link, so the duplicate plugin allowance still matches
    it - see --duplicate-plugins - and the reports name the plugin of
    the role, not the file which implements it.
    The copy reads no plugin file - a plugin which is a symlink to a
    directory cannot be read as a file: the original content of the
    plugins shared by several roles is recorded by the import rewriting,
    at its first encounter with each file - see rewrite_plugin_imports.
    Returns True if dest now holds the plugin (it was copied, or it was
    already present with the same content), False if it was skipped because
    of a collision, or because it is an allowed duplicate plugin of
    another role.
    duplicate_plugins - the file names of the plugins which several
    roles of the collection ship as duplicates which are expected and
    ok - see --duplicate-plugins: when the name of src is one of them,
    and dest is already owned by another role of the collection, src is
    skipped without comparing the contents, and the copy of the owner
    is kept - the first conversion of the plugin wins; the owner may
    still update the plugin it owns, because the destinations owned by
    the roles of this conversion are not loaded into copied_plugins -
    see _load_plugin_ownership.
    """
    # the target which the symlink src, if it is one whose target is
    # inside the source module_utils dir, is created with at dest - see
    # _relocated_link_target - computed before an already present dest is
    # accepted, which the dest link is compared with directly: a symlink
    # at dest which does not point to the relocated collection target -
    # e.g. one left over from a previous conversion, pointing into the
    # source checkout - is not accepted, but proceeds through the
    # relocation below, so that the collection does not hold a link into
    # the source checkout
    # the file which the copy reads and copies - src itself, or, for a
    # link whose target is outside the plugin directories of the roles
    # of the conversion, the real file it points at - see below: the
    # name of the shipped plugin stays the name of the link, so the
    # duplicate plugin allowance still matches it - see
    # --duplicate-plugins - and the reports name the plugin of the
    # role, not the file which implements it
    copy_src = src
    relocated_target = None
    if src.is_symlink() and relocate:
        # a link to a plugin of another role of the conversion - a
        # plugin of its library, action_plugins, ... - is an error of
        # the role, which the conversion rejects: a plugin is converted
        # as the plugin of the role which ships it - its imports are
        # rewritten for the module_utils of that role - and the plugin
        # directories of the roles of a collection are not shared
        # between them, unlike their module_utils - a link into the
        # module_utils of another role is the supported way to share
        # code - see _relocated_link_target
        source_roots = relocate[0]
        target_src, src_base = _find_source_root(
            src.parent / os.readlink(src), source_roots
        )
        if src_base is not None:
            plugin, target_role = source_roots[src_base]
            if plugin != "module_utils" and target_role != src_role:
                _report_plugin_collision(
                    f"Plugin {src} of the role {src_role} is a link to "
                    f"{target_src}, a plugin of the role {target_role} - "
                    "a role must not link to the plugins of another role "
                    "of the collection: a plugin is converted as the "
                    "plugin of the role which ships it - its imports are "
                    "rewritten for the module_utils of that role - and "
                    "the plugin directories of the roles of a collection "
                    "are not shared between them, unlike their "
                    "module_utils - remove the link, or move the code it "
                    "points at into the module_utils of a role of the "
                    "collection",
                    collisions,
                )
                return False
        relocated_target = _relocated_link_target(src, dest, relocate)
        if relocated_target is None:
            # the target of the link is outside the plugin directories
            # of the roles of the conversion - e.g. a module of a
            # sub-role linked to the plugins directory of its
            # repository, which is not one of the legacy plugin
            # directories of the roles: the collection holds the real
            # file the link points at, not the link - see
            # _resolved_plugin_link
            resolved_src = _resolved_plugin_link(src)
            if resolved_src is not None:
                copy_src = resolved_src
    if dest.exists() or dest.is_symlink():
        if (
            duplicate_plugins
            and src.name in duplicate_plugins
            and dest in copied_plugins
        ):
            # an allowed duplicate plugin - see --duplicate-plugins:
            # dest is owned by another role of the collection, and the
            # plugin is a duplicate which is expected and ok - the
            # first conversion of it is kept, and this copy is skipped,
            # without comparing the contents; the owner may still
            # update the plugin it owns, because the destinations owned
            # by the roles of the conversion are not loaded into
            # copied_plugins - see _load_plugin_ownership
            logging.info(
                f"Skipping plugin {src} - an allowed duplicate plugin, "
                f"see --duplicate-plugins - {dest} was copied from role "
                f"{copied_plugins[dest]}"
            )
            return False
        if relocated_target is not None:
            # src is a symlink whose target is relocated: the already
            # present dest matches when it is a symlink which points to
            # the planned relocated collection target - the dest link
            # points inside the collection, and resolves to the copy of
            # the target there, not to the source file which the src
            # link resolves to, so _plugin_files_same cannot be used to
            # compare them
            same_plugin = dest.is_symlink() and os.path.normpath(
                os.readlink(dest)
            ) == os.path.normpath(relocated_target)
        else:
            recorded_source = _recorded_plugin_source(dest)
            if recorded_source is not None:
                # the dest was copied by a previous conversion of the
                # release builder - it holds the rewritten output of
                # the role which owns it, not the source that role
                # copied, so it cannot be compared with the source of
                # this copy: compare the source of this copy with the
                # recorded source of the owner - when they are the
                # same, the import rewriting compares the outputs, and
                # it rejects the plugin when they differ - see
                # rewrite_plugin_imports
                source_hash = _plugin_source_hash(copy_src)
                same_plugin = source_hash is not None and source_hash == recorded_source
            else:
                # no relocated target - an ordinary plugin file or a symlink
                # copied as is: the already present dest matches when it is
                # the same file, or a regular file with the same content
                same_plugin = _plugin_files_same(copy_src, dest)
        if same_plugin:
            # the original content of the shared plugin is not recorded
            # here - the copy reads no plugin file, which would fail
            # for a plugin which is a symlink to a sub-directory of the
            # module_utils - it is recorded by the import rewriting, at
            # its first encounter with each file - see
            # rewrite_plugin_imports
            logging.debug(f"Plugin {src} is already present at {dest}")
            copied_plugins.setdefault(dest, src_role)
            return True
        if dest.is_dir() and not dest.is_symlink():
            # a real directory occupies the place of the file or the
            # symlink - it cannot be overwritten by it, and it must not
            # be written into
            if not _replace_dest_entry(dest, src, copied_plugins, src_role, collisions):
                return False
        elif dest in copied_plugins:
            # a plugin conflict - reported at the error level, so that it
            # is visible at the default CLI log level too
            _report_plugin_collision(
                f"Plugin {dest} was copied from role {copied_plugins[dest]}, and "
                f"plugin {src} from role {src_role} has the same name but a "
                f"different content - skipping {src}; one of the plugins must "
                "be renamed",
                collisions,
            )
            return False
        else:
            # dest is a stale file left over from a previous conversion of
            # this collection - overwrite it - note that copy2 cannot
            # overwrite a symlink, it has to be removed first
            dest.unlink()
    elif dest in copied_plugins:
        # no file is present at dest, but the destination is owned by a
        # role of another conversion of this collection, whose record is
        # retained until its file is reconciled - see
        # _load_plugin_ownership: this copy is checked against the
        # recorded source of the owner, like a copy over an already
        # present destination
        if duplicate_plugins and src.name in duplicate_plugins:
            # an allowed duplicate plugin - see --duplicate-plugins:
            # the contents of the allowed duplicates are not compared,
            # and the missing file is replaced by this copy, which takes
            # the record over - the owner may still update the plugin
            # when its conversion ships it again
            logging.info(
                f"Copying plugin {src} to {dest} - an allowed duplicate "
                f"plugin, which replaces the missing file of the role "
                f"{copied_plugins[dest]}"
            )
            dest.parent.mkdir(parents=True, exist_ok=True)
            if relocated_target is not None:
                dest.symlink_to(relocated_target)
            else:
                copy2(copy_src, dest, follow_symlinks=False)
            copied_plugins[dest] = src_role
            return True
        recorded_source = _recorded_plugin_source(dest)
        source_hash = _plugin_source_hash(copy_src)
        if (
            recorded_source is not None
            and source_hash is not None
            and source_hash == recorded_source
        ):
            # the same original source as the one the owner copied - the
            # missing file is replaced by this copy of it, and the record
            # of the owner is kept - the plugin is shared; the file holds
            # the original content, not a converted output, so the
            # import rewriting processes it as a file of this conversion
            # - the destination is not mapped in plugin_roles, see
            # _load_plugin_ownership
            logging.info(
                f"Copying plugin {src} to {dest} - replacing the missing "
                f"file of the role {copied_plugins[dest]} with the same "
                "original source"
            )
            dest.parent.mkdir(parents=True, exist_ok=True)
            if relocated_target is not None:
                dest.symlink_to(relocated_target)
            else:
                copy2(copy_src, dest, follow_symlinks=False)
            copied_plugins.setdefault(dest, src_role)
            return True
        # a plugin conflict - reported at the error level, so that it
        # is visible at the default CLI log level too
        _report_plugin_collision(
            f"Plugin {dest} was copied from role {copied_plugins[dest]}, "
            f"and plugin {src} from role {src_role} has the same name but "
            f"a different content - skipping {src}; one of the plugins "
            "must be renamed",
            collisions,
        )
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    logging.info(f"Copying plugin {src} to {dest}")
    if relocated_target is not None:
        # the link target is rewritten to the relocated location of the
        # target - copy2 would copy the link with the original target,
        # which may dangle after the relocation
        dest.symlink_to(relocated_target)
        copied_plugins[dest] = src_role
        return True
    copy2(copy_src, dest, follow_symlinks=False)
    copied_plugins[dest] = src_role
    return True


def _is_compiled_bytecode(path):
    """Return True when the path is a compiled Python bytecode file or
    directory - a __pycache__ directory, or a .pyc file: the bytecode is
    a build artifact of the source checkout, not a plugin - it is not
    shipped, also because its content differs between the roles by
    construction - the paths and the timestamps of the sources are
    embedded in it - so it would collide at the plugin destinations
    shared by the roles of the collection - see _copy_plugin_tree."""
    return path.name == "__pycache__" or path.suffix == ".pyc"


def _copy_plugin_tree(
    src, dest, copied_plugins, src_role, relocate, collisions, duplicate_plugins=None
):
    """Copy the plugin directory tree src to dest, file by file, so that
    collisions with plugins copied from other roles can be detected.
    The compiled bytecode of the Python files - a __pycache__ directory,
    or a .pyc file - is not copied - see _is_compiled_bytecode.
    A real directory at dest is merged with src - e.g. a sub-directory of
    module_utils, which is shared by the roles of the collection; a file
    or a symlink at dest, where src is a directory, is replaced only if
    it was not copied from a role of this conversion - see
    _replace_dest_entry - so that the copy does not descend into it, in
    particular not through a symlink, which could modify a file outside
    the collection.
    Returns the list of the destination files."""
    plugin_files = []
    if not src.is_dir() or not _prepare_plugin_directory(
        src, dest, copied_plugins, src_role, collisions
    ):
        return plugin_files
    for item in sorted(src.iterdir()):
        if _is_compiled_bytecode(item):
            logging.debug(f"Skipping compiled bytecode {item}")
            continue
        subdest = dest / item.name
        if item.is_dir() and not item.is_symlink():
            plugin_files.extend(
                _copy_plugin_tree(
                    item,
                    subdest,
                    copied_plugins,
                    src_role,
                    relocate,
                    collisions,
                    duplicate_plugins,
                )
            )
        elif _copy_plugin_file(
            item,
            subdest,
            copied_plugins,
            src_role,
            relocate,
            collisions,
            duplicate_plugins,
        ):
            plugin_files.append(subdest)
            _record_plugin_source(subdest, item)
    return plugin_files


def convert_role_plugins(
    src_path,
    dest_path,
    new_role,
    copied_plugins=None,
    *,
    collisions=None,
    role_names=None,
    flat_utility_owners=None,
    duplicate_plugins=None,
):
    """Convert the plugins in the legacy role plugin directories (library,
    filter_plugins, test_plugins, etc.) of the role at src_path to top-level
    plugins of the collection at dest_path.

    library/*.py are copied to dest_path/plugins/modules/*.py
    module_utils/*.py are copied to dest_path/plugins/module_utils/NEW_ROLE/*.py
    module_utils/subdir/*.py are copied to
    dest_path/plugins/module_utils/subdir/*.py
    the other plugin dirs e.g. filter_plugins/*.py are copied to
    dest_path/plugins/filter/*.py, etc.

    The directory-entry collision policy is applied to the role-specific
    directory plugins/module_utils/NEW_ROLE before its children - the
    utility files directly in the module_utils dir of the role - are
    copied into it: a real directory at the path is merged with them,
    while a file or a symlink at the path is replaced only if it is
    left over from a previous conversion of the collection - an entry
    copied from another role of this conversion is a collision, which
    is reported, while the existing entry is kept and the utility files
    of the role are skipped, so that a symlink at the path cannot
    redirect the copy of the children - see _replace_dest_entry.

    This is used for the main role as well as for its sub-roles - the plugins
    of all of the roles live in the same top-level plugins directories of the
    collection.
    copied_plugins is a dict shared across the calls for the main role and
    its sub-roles, used to detect collisions between plugins with the same
    name but different content - see _copy_plugin_file.
    duplicate_plugins - the file names of the plugins which several
    roles of the collection ship as duplicates which are expected and
    ok - see --duplicate-plugins and _copy_plugin_file - is passed to
    the copies of the plugin files.

    Returns the list of the destination plugin files.
    """
    if copied_plugins is None:
        copied_plugins = {}
    plugin_dir = dest_path / "plugins"
    plugin_files = []
    # If plugin is in SUBDIR (currently, just module_utils),
    #   module_utils/*.py are to dest_path/plugins/module_utils/ROLE/*.py
    #   module_utils/subdir/*.py are to dest_path/plugins/module_utils/subdir/*.py
    SUBDIR = ("module_utils",)
    # used to rewrite the targets of the symlinks to the utility files, so
    # that the links remain valid after the relocation - see
    # _relocated_link_target
    if role_names is None:
        role_names = {src_path: new_role}
    # the source roots of the relocation cover the plugin directories of
    # all the roles of the conversion - mapped to their plugin names and
    # their collection role names - so that a link between the converted
    # plugin directories - e.g. a library module linked to an action
    # plugin of its role - is rewritten to the relocated target of the
    # link: the module_utils roots keep the role-specific layout rule -
    # see _relocated_link_target
    source_roots = {
        Path(os.path.abspath(path / plugin)): (plugin, name)
        for path, name in role_names.items()
        for plugin in PLUGINS
    }
    relocate = (source_roots, plugin_dir / "module_utils")
    plugin_dirs = [
        src_path / plugin for plugin in PLUGINS if (src_path / plugin).is_dir()
    ]
    if plugin_dirs and not _prepare_plugin_directory(
        src_path, plugin_dir, copied_plugins, new_role, collisions
    ):
        return plugin_files
    for src in plugin_dirs:
        dest = plugin_dir / dir_to_plugin(src.name)
        if src.name not in SUBDIR:
            plugin_files.extend(
                _copy_plugin_tree(
                    src,
                    dest,
                    copied_plugins,
                    new_role,
                    relocate,
                    collisions,
                    duplicate_plugins,
                )
            )
            continue
        if not _prepare_plugin_directory(
            src, dest, copied_plugins, new_role, collisions
        ):
            continue
        role_dest = dest / new_role
        for item in sorted(src.iterdir()):
            if _is_compiled_bytecode(item):
                # the compiled bytecode is not shipped - see
                # _is_compiled_bytecode
                logging.debug(f"Skipping compiled bytecode {item}")
                continue
            rel = Path(item.name)
            item_dest = _module_utils_dest(src, rel, dest, new_role)
            if item.is_dir() and not item.is_symlink():
                plugin_files.extend(
                    _copy_plugin_tree(
                        item,
                        item_dest,
                        copied_plugins,
                        new_role,
                        relocate,
                        collisions,
                        duplicate_plugins,
                    )
                )
            elif (
                item_dest.parent != role_dest
                or _prepare_plugin_directory(
                    src, role_dest, copied_plugins, new_role, collisions
                )
            ) and _copy_plugin_file(
                item,
                item_dest,
                copied_plugins,
                new_role,
                relocate,
                collisions,
                duplicate_plugins,
            ):
                plugin_files.append(item_dest)
                _record_plugin_source(item_dest, item)
                if flat_utility_owners is not None and item_dest.parent == role_dest:
                    flat_utility_owners[item_dest] = os.fsencode(new_role)
    return plugin_files


def _realpath_in_collection(path):
    """Return the real path of path if it is inside the collection at
    config["dest_path"], None otherwise - e.g. None for a symlink whose
    target is a file outside the collection."""
    resolved = Path(os.path.realpath(path))
    dest = Path(os.path.realpath(config["dest_path"]))
    try:
        resolved.relative_to(dest)
    except ValueError:
        return None
    return resolved


def _plugin_file_key(path):
    """Return the key which identifies the plugin file at path for the
    bookkeeping of the import rewriting - the original content of the
    file and the role it was rewritten for: the real path of the file if
    it is inside the collection, so that a symlink and its target, which
    are two entry points for the same file, share one record; the path
    itself otherwise - a symlink to a file outside the collection is
    replaced with a regular file when it is written, see
    _write_plugin_bytes, so it is a resource of its own."""
    resolved = _realpath_in_collection(path)
    if resolved is not None:
        return resolved
    return path


def _write_plugin_bytes(full_path, new_text):
    """Write new_text to the plugin file full_path.  full_path may be a
    symlink whose target is outside the destination collection - e.g.
    one left over from a previous conversion of the collection, which
    points into the source checkout - see _copy_plugin_file; the copy
    holds no such link of its own, a plugin link whose target is
    outside the plugin directories of the roles of the conversion is
    copied as the real file it points at - see _resolved_plugin_link:
    writing through such a link would modify the file it points to,
    outside the collection.  The link is replaced with a regular file
    holding the rewritten content, so that the collection is
    self-contained, and the file the link pointed to is left untouched.
    A symlink whose target is inside the collection is written through,
    so that the link and its target stay together - see
    _relocated_link_target."""
    if full_path.is_symlink() and _realpath_in_collection(full_path) is None:
        # the target of the link is outside the collection - do not
        # write through the link
        logging.warning(
            f"Plugin symlink {full_path} -> {os.readlink(full_path)} "
            f"points outside the collection {config['dest_path']} - "
            "replacing it with a regular file with the rewritten "
            "content, so that the file it points to is not modified"
        )
        full_path.unlink()
    full_path.write_bytes(new_text)


PLUGIN_OWNERSHIP_STATE_FILENAME = ".lsr_role2collection_state.json"


def _plugin_ownership_state_path(top_dest_path):
    """Return the path of the file which holds the plugin ownership
    state of the collections converted into top_dest_path - see
    _load_plugin_ownership."""
    return Path(top_dest_path) / PLUGIN_OWNERSHIP_STATE_FILENAME


def _plugin_source_hash(src):
    """Return the SHA-256 hex digest of the content of the plugin
    source file src, read through a symlink, or None when it cannot be
    read - e.g. a symlink to a sub-directory of the module_utils, which
    is copied as a symlink - see _copy_plugin_file."""
    try:
        return hashlib.sha256(src.read_bytes()).hexdigest()
    except OSError:
        return None


def _record_plugin_source(dest, src):
    """Record the source file src of the destination plugin dest, for
    the import rewriting - which computes the output of this conversion
    from the original content of the source, because the destination
    may hold the rewritten output of another role's conversion - see
    rewrite_plugin_imports - and for the plugin ownership state - which
    records the hash of the source the owner copied - see
    _save_plugin_ownership.  The sources are recorded only when the
    conversion tracks them - see role2collection."""
    sources = config.get("plugin_sources")
    if sources is not None:
        sources[dest] = src


def _recorded_plugin_source(dest):
    """Return the hash of the original source which the previous
    conversion of the role that owns the destination plugin dest copied
    it from, or None when it was not recorded, or when its source could
    not be read - see _load_plugin_ownership and _save_plugin_ownership.
    The destination of a previous conversion holds the rewritten output
    of its owner, not the source it copied, so the copy of a plugin of
    this conversion compares the sources - see _copy_plugin_file."""
    state_sources = config.get("plugin_state_sources")
    if not state_sources:
        return None
    return state_sources.get(dest)


def _state_collection_sections(entries):
    """Return the plugin and the builtin usage sections of the state
    entry of a collection - see _save_plugin_ownership: the plugins
    which the roles of the collection ship, with their owners and their
    original sources, and the builtin names which their tasks call with
    their bare names, with the roles which call them.  The entry of the
    earlier versions of the state held the plugins alone, without the
    sections - such an entry is returned as the plugin section."""
    if not isinstance(entries, dict):
        return {}, {}
    if "plugins" in entries or "builtin_usage" in entries:
        plugins = entries.get("plugins")
        builtin_usage = entries.get("builtin_usage")
        return (
            plugins if isinstance(plugins, dict) else {},
            builtin_usage if isinstance(builtin_usage, dict) else {},
        )
    return entries, {}


def _load_plugin_ownership(top_dest_path, collection_dir, fqcn, own_roles):
    """Load the plugin ownership state persisted by the previous
    conversions of the collection - the release builder converts each
    role of the collection with its own invocation of the converter,
    so the ownership of the plugin destinations cannot be tracked in
    the memory of one conversion, and it is persisted in the state file
    of the collection tree - see _save_plugin_ownership.

    fqcn is the fully qualified name of the collection at
    collection_dir, and own_roles are the names of the roles this
    conversion converts.  Returns the quintuple (copied_plugins,
    plugin_roles, state_sources, builtin_usage, state): copied_plugins
    maps the
    destination plugin files to the roles which own them - the
    per-conversion map of _copy_plugin_file, extended with the
    destinations owned by the other roles of the collection; plugin_roles
    maps the resolved targets of the destination files to their owners -
    the per-conversion map of rewrite_plugin_imports; state_sources maps
    the destinations to the hashes of the original sources their owners
    copied them from - see _recorded_plugin_source; builtin_usage maps
    the builtin names which the tasks of the roles of the other
    conversions of the collection call with their bare name to those
    roles - see _check_builtin_plugin_names; state is the raw state of
    all the collections of the file, to be updated and saved back - see
    _save_plugin_ownership.

    The entries of the roles of this conversion are not returned: the
    same owner may update the plugins it owns - see the review of the
    copy in _copy_plugin_file - so its entries are dropped, and the
    conversion records them again.  The entries of the absent owners
    are retained even when no file is present at their destination
    anymore: the ownership state coordinates the conversions of the
    roles of the collection - see _save_plugin_ownership - so a record
    is kept until its file is reconciled - replaced by a copy with the
    same original source, or by an allowed duplicate which takes the
    record over - see _copy_plugin_file - or removed by the conversion
    of its owner, which no longer ships the plugin: a plugin of
    another role must not take the destination over while the file of
    its owner is missing.  The destinations without a file are not
    mapped in plugin_roles: they hold no converted content of another
    role which the import rewriting would have to compare with.

    A state file which does not exist is the first conversion of the
    collection tree, which starts from an empty state.  A state file
    which is present but cannot be read, or which does not hold valid
    JSON, or whose JSON is not an object, is an error of the
    conversion: the loader reports it and raises, so the conversion
    stops before any plugin is copied - see role2collection - and the
    file is left as it is.  Starting from an empty state instead would
    let the save-back replace the file with the records of this
    conversion alone, destroying the records of the other collections
    of the tree."""
    state = {}
    path = _plugin_ownership_state_path(top_dest_path)
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        # the collection tree holds no state yet - this is the first
        # conversion which records the ownership of its plugins
        state = {}
    except (OSError, ValueError) as ex:
        # the state cannot be read or does not hold valid JSON - the
        # conversion must stop instead of starting from an empty
        # state: the save-back would then replace the file with the
        # records of this conversion alone, destroying the records of
        # the other collections of the tree - the file is left as it
        # is, for its owner to repair - see role2collection
        logging.error(f"Could not load the plugin ownership state {path}: {ex}")
        raise
    if not isinstance(state, dict):
        # the same rejection as an unreadable state - see above
        logging.error(f"The plugin ownership state {path} is not an object")
        raise ValueError(f"{path} is not an object")
    entries = state.get(fqcn)
    if not isinstance(entries, dict):
        entries = {}
    plugin_entries, usage_entries = _state_collection_sections(entries)
    copied_plugins = {}
    plugin_roles = {}
    state_sources = {}
    for rel, entry in sorted(plugin_entries.items()):
        if not isinstance(entry, dict):
            continue
        owner = entry.get("owner")
        if not isinstance(owner, str) or owner in own_roles:
            continue
        dest = collection_dir / rel
        copied_plugins[dest] = owner
        state_sources[dest] = entry.get("source")
        if dest.exists() or dest.is_symlink():
            plugin_roles[_plugin_file_key(dest)] = owner
    builtin_usage = {}
    for name, roles in usage_entries.items():
        if isinstance(roles, list) and all(isinstance(role, str) for role in roles):
            other_roles = sorted(set(roles) - own_roles)
            if other_roles:
                builtin_usage[name] = other_roles
    return copied_plugins, plugin_roles, state_sources, builtin_usage, state


def _save_plugin_ownership(
    top_dest_path,
    collection_dir,
    fqcn,
    copied_plugins,
    builtin_usage,
    own_roles,
    state,
):
    """Save the plugin ownership state of the collection at
    collection_dir (its fully qualified name is fqcn) - the state file
    maps each collection to its plugins: the path of the destination
    relative to the collection, the role which owns it, and the hash of
    the original source the owner copied it from, which the next
    conversion of another role compares its source with - see
    _recorded_plugin_source - and to the builtin names which the tasks
    of its roles call with their bare name, with the roles which call
    them, which the conversion of a role which ships a plugin with such
    a name checks - see _check_builtin_plugin_names.  builtin_usage is
    the set of the names recorded by this conversion - see
    _record_builtin_usage - attributed to its roles, own_roles; the
    names which the roles of the other conversions call keep their
    recorded roles.  The records of the destinations without a file -
    the retained records of the absent owners, see
    _load_plugin_ownership - are saved as they are, so that the
    conversion of another role cannot erase them.  copied_plugins is
    the per-conversion map of
    _copy_plugin_file, extended with the destinations loaded from the
    state - see _load_plugin_ownership; state is the raw state of all
    the collections of the file, with the entry of this collection
    replaced.  The entries of the destinations which this conversion
    did not copy keep their recorded source."""
    sources = config.get("plugin_sources") or {}
    previous = state.get(fqcn)
    if not isinstance(previous, dict):
        previous = {}
    previous_plugins, previous_usage = _state_collection_sections(previous)
    entries = {}
    for dest, owner in copied_plugins.items():
        try:
            rel = os.fspath(dest.relative_to(collection_dir))
        except ValueError:
            # not inside the collection - cannot happen, the plugins
            # are copied into it - ignored, in case it ever does
            continue
        entry = {"owner": owner}
        if dest in sources:
            entry["source"] = _plugin_source_hash(sources[dest])
        else:
            # the destination was not copied by this conversion - keep
            # the source recorded by the conversion of its owner
            prev_entry = previous_plugins.get(rel)
            entry["source"] = (
                prev_entry.get("source") if isinstance(prev_entry, dict) else None
            )
        entries[rel] = entry
    usage = {}
    for name, roles in previous_usage.items():
        if isinstance(roles, list) and all(isinstance(role, str) for role in roles):
            kept_roles = sorted(set(roles) - own_roles)
            if kept_roles:
                usage[name] = kept_roles
    for name in builtin_usage:
        usage[name] = sorted(set(usage.get(name, ())) | own_roles)
    state[fqcn] = {"plugins": entries, "builtin_usage": usage}
    path = _plugin_ownership_state_path(top_dest_path)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # the state is written to a temporary file in the same
        # directory, which is renamed over the state file: the rename
        # is atomic, so the state file is replaced as a whole or not at
        # all - a failed or interrupted save leaves the previous,
        # usable state file in place, never a partial or unusable one
        tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(tmp_path, path)
    except OSError as ex:
        # a failed save is an error of the conversion, not a warning:
        # the state coordinates the conversions of the roles of the
        # collection - a conversion whose state was not saved would let
        # the later conversions overwrite its plugins and take over the
        # bare builtin names its tasks call - so the failure is
        # surfaced in the status of the CLI, and the last usable state
        # is preserved - see role2collection
        logging.error(f"Could not save the plugin ownership state {path}: {ex}")
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _ast_node_span(node, line_starts):
    """Return the (start, end) byte offsets of the source span of the
    ast node in a bytes text whose lines start at the byte offsets
    line_starts - the column offsets of the ast are UTF-8 byte offsets,
    so the text must be the UTF-8 representation of the source: a
    source encoded differently is converted to its UTF-8 representation
    for the rewriting, and the result is encoded back - see
    _rewrite_alias_scope."""
    start = line_starts[node.lineno - 1] + node.col_offset
    end = line_starts[node.end_lineno - 1] + node.end_col_offset
    return (start, end)


def _subtract_spans(spans, holes):
    """Return the (start, end) spans with the holes - a list of
    (start, end) spans - removed from them."""
    result = []
    for start, end in spans:
        pieces = [(start, end)]
        for hole_start, hole_end in holes:
            next_pieces = []
            for piece_start, piece_end in pieces:
                if hole_end <= piece_start or hole_start >= piece_end:
                    next_pieces.append((piece_start, piece_end))
                    continue
                if hole_start > piece_start:
                    next_pieces.append((piece_start, hole_start))
                if hole_end < piece_end:
                    next_pieces.append((hole_end, piece_end))
            pieces = next_pieces
        result.extend(pieces)
    return result


def _function_arg_names(args):
    """Return the names of the parameters of the ast.arguments node
    args."""
    names = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
    if args.vararg is not None:
        names.append(args.vararg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return names


# the ast node classes of the capture patterns of the cases of a match
# statement - `case u`, `case P as u`, `case [*u]`, `case {**u}` - see
# _match_capture_name; the match statement needs Python 3.10, and its
# node classes are absent from the ast module of the earlier versions,
# in which the empty tuple recognizes no capture
MATCH_CAPTURE_NODES = tuple(
    getattr(ast, name)
    for name in ("MatchAs", "MatchStar", "MatchMapping")
    if hasattr(ast, name)
)


def _match_capture_name(node):
    """Return the name which the capture pattern node of a case of a
    match statement binds, or None when the node is not a capture
    pattern, or when the pattern captures no name: a MatchAs binds
    node.name - `case u` captures u directly, `case P as u` captures u
    for the pattern P - a MatchStar binds node.name - `case [*u]` -
    and a MatchMapping binds node.rest - `case {**rest}`.  The capture
    binds its name in the scope which encloses the match statement -
    a case is no scope of its own - so a capture of the name of an
    aliased import shadows the alias from the case on, and it is a
    rebinding of it - see _function_binds_name and
    _scope_rebind_offset."""
    if isinstance(node, MATCH_CAPTURE_NODES):
        return getattr(node, "name", None) or getattr(node, "rest", None)
    return None


def _function_binds_name(func, alias):
    """Return True when the function or lambda node func binds the name
    alias: as one of its parameters, or as a local variable of its
    whole scope - a name assigned anywhere in the body of a function is
    local to the whole function, so the module-level alias is shadowed
    everywhere in it, and a reference to the module path must keep the
    qualified path there, which resolves through the top-level package
    of the collection, not through the shadowed name.  A capture
    pattern of a case of a match statement binds its name in the
    enclosing scope like a local variable - see _match_capture_name.
    The nested
    function and lambda scopes are not descended into - they bind their
    own names, and they are examined on their own."""
    if alias in _function_arg_names(func.args):
        return True
    body = func.body if isinstance(func.body, list) else [func.body]
    stack = list(reversed(body))
    while stack:
        node = stack.pop()
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            # a nested scope - do not descend into it; a nested def
            # binds its name in this scope, a lambda has no name
            if not isinstance(node, ast.Lambda) and node.name == alias:
                return True
            continue
        if (
            isinstance(node, ast.Name)
            and node.id == alias
            and isinstance(node.ctx, (ast.Store, ast.Del))
        ):
            # an assignment, a loop, with, comprehension or except
            # target, or a walrus expression - a local variable of the
            # whole function; the targets of a comprehension bind their
            # own scope, but a reference rewritten to the alias inside
            # it would resolve to the target, so it is counted as a
            # binding of the function too
            return True
        if isinstance(node, ast.alias) and (
            node.asname == alias
            or (node.asname is None and node.name.split(".")[0] == alias)
        ):
            # an import binds the name it is imported as
            return True
        if isinstance(node, ast.ExceptHandler) and node.name == alias:
            # an except clause binds its name
            return True
        if _match_capture_name(node) == alias:
            # a capture pattern of a case of a match statement binds
            # its name in the enclosing scope - the function - see
            # _match_capture_name
            return True
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return False


def _scope_rebind_offset(body, alias, clause_start, line_starts):
    """Return the byte offset of the first binding of the name alias in
    the statement list body which follows the byte offset clause_start
    of the aliased import clause, or None when no binding of the name
    follows it: an assignment, an augmented assignment, a deletion, a
    loop, a with or an except target, or a walrus expression of the
    name, a function or a class definition of it, an import of it, or
    a capture pattern of a case of a match statement - see
    _match_capture_name - the alias is bound to
    the module of the import only until the first
    such rebinding, and a reference after it does not resolve to the
    module anymore, so it keeps the qualified collection module path -
    see _rewrite_alias_scope.  The statements of the nested function,
    lambda, class and comprehension scopes are not descended into: they
    bind their own names, and the spans of the functions which bind the
    name are excluded from the alias rewriting separately - see
    _function_binds_name.  An assignment expression - a walrus - inside
    a comprehension is the exception: it binds its target in the
    enclosing scope, so it is a rebinding here, which invalidates the
    alias from the start of the comprehension - the comprehension
    iterates, so its references run again after the walrus - or of the
    loop which contains it.  The import clause itself is not a rebinding
    - it binds the alias to the module.  The positions of the import
    aliases need Python 3.10, so the offset of the whole import
    statement is used for an import which rebinds the name. A loop
    containing a rebind invalidates the alias from the start of the loop:
    references before the rebind can execute again on the next iteration."""
    rebind = None

    def record(offset, loop_start):
        # keep the first binding which follows the import clause - the
        # clause itself, and any binding before it, rebinds the name to
        # the module of the import, and the references after the clause
        # still resolve to it
        nonlocal rebind
        if offset > clause_start:
            if loop_start is not None:
                offset = min(offset, loop_start)
            if rebind is None or offset < rebind:
                rebind = offset

    stack = [(node, None) for node in reversed(body)]
    while stack:
        node, loop_start = stack.pop()
        if loop_start is None and isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            loop_start = _ast_node_span(node, line_starts)[0]
        if isinstance(node, ast.Name):
            if node.id == alias and isinstance(node.ctx, (ast.Store, ast.Del)):
                # an assignment, an augmented assignment or a deletion
                # target, a loop, a with or an except target, or a
                # walrus expression - a binding of the name at this
                # level; a Load of the name is a reference, not a
                # binding
                record(_ast_node_span(node, line_starts)[0], loop_start)
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # a nested function binds its name in this scope - do not
            # descend into its body: it binds its own names
            if node.name == alias:
                record(_ast_node_span(node, line_starts)[0], loop_start)
            continue
        if isinstance(node, (ast.Lambda, ast.ClassDef)):
            # a nested scope - do not descend into it; a nested class
            # binds its name in this scope
            if isinstance(node, ast.ClassDef) and node.name == alias:
                record(_ast_node_span(node, line_starts)[0], loop_start)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            # an import binds the name it is imported as
            if any(
                name.asname == alias
                or (name.asname is None and name.name.split(".")[0] == alias)
                for name in node.names
            ):
                record(_ast_node_span(node, line_starts)[0], loop_start)
            continue
        if isinstance(node, ast.ExceptHandler) and node.name == alias:
            # an except clause binds its name
            record(_ast_node_span(node, line_starts)[0], loop_start)
        if _match_capture_name(node) == alias:
            # a capture pattern of a case of a match statement binds
            # its name in this scope, at its case - see
            # _match_capture_name
            record(_ast_node_span(node, line_starts)[0], loop_start)
            continue
        if isinstance(
            node,
            (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp),
        ):
            # a comprehension binds the names of its targets in its own
            # scope - do not descend into it, and its iteration targets
            # are not bindings of this scope; an assignment expression
            # - a walrus - inside it binds its target in the enclosing
            # scope, though: it is a rebinding of the alias here - the
            # comprehension iterates, so the rebinding can happen
            # before any of its references, which run again on the next
            # iteration - and the alias is invalidated from the start
            # of the comprehension, or of the loop which contains it;
            # the references which follow keep the qualified collection
            # module path - see _rewrite_alias_scope.  A walrus of the
            # alias name inside a nested lambda or function of the
            # comprehension binds the scope of that function, not this
            # one, but it is counted as a rebinding here too: the
            # alias certainty cannot be established, and the qualified
            # path is preserved
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.NamedExpr)
                    and isinstance(child.target, ast.Name)
                    and child.target.id == alias
                ):
                    record(_ast_node_span(node, line_starts)[0], loop_start)
                    break
            continue
        stack.extend((child, loop_start) for child in ast.iter_child_nodes(node))
    return rebind


def _class_independent_bodies(node, line_starts):
    """Find nested scopes whose bodies don't look up names in the class."""
    spans = []
    stack = list(node.body)
    while stack:
        member = stack.pop()
        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            spans.append(
                (
                    _ast_node_span(member.body[0], line_starts)[0],
                    _ast_node_span(member, line_starts)[1],
                )
            )
        elif isinstance(member, ast.Lambda):
            spans.append(_ast_node_span(member.body, line_starts))
        else:
            stack.extend(ast.iter_child_nodes(member))
    return spans


def _deferred_body_spans(tree, owner, rebind, line_starts):
    """Return the (start, end) byte spans of the deferred bodies of the
    ast tree which are defined before the byte offset rebind of the
    first rebinding of the alias in the scope of the aliased import:
    the body of a function or a lambda is not executed at its
    definition - it runs when the function is invoked, which may be
    after the rebinding, when the alias does not hold the module of the
    import anymore - so the references in it are not known to resolve
    through the alias, and they keep the qualified collection module
    path, which resolves through the top-level package of the
    collection, the way the original path resolved in the source - the
    source reference never went through the alias, so this preserves
    its behavior at any invocation time.  The spans start at the first
    statement of the body: the signature of a deferred function - its
    decorators and its default arguments - is evaluated at the
    definition, before the rebinding, so the references in it still
    resolve through the alias, and they are rewritten to it.  The
    bodies of the methods and the nested scopes of a class are deferred
    too - see _class_independent_bodies - while the class body itself
    is executed at the definition of the class, before the rebinding.
    A generator expression is deferred as well - its element is
    evaluated when the generator is iterated, not at its definition -
    so the whole expression before the rebinding is excluded.  The
    deferred bodies which are defined after the rebinding are not
    listed: they are within the span which the rebinding itself
    excludes - see _alias_rewrite_exclusions.  owner is the scope which
    owns the aliased import, if any: its own body is not deferred - the
    immediate references of the owner which precede the rebinding are
    still rewritten to the alias."""
    spans = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            if node is owner:
                # the scope which owns the import - its immediate
                # references before the rebinding are not deferred
                continue
            span = _ast_node_span(node, line_starts)
            if span[0] >= rebind:
                # defined at or after the rebinding - within the span
                # which the rebinding itself excludes
                continue
            if isinstance(node, ast.Lambda):
                # the body of the lambda is deferred, the lambda
                # expression itself is evaluated at its definition
                spans.append(_ast_node_span(node.body, line_starts))
            else:
                spans.append(
                    (
                        _ast_node_span(node.body[0], line_starts)[0],
                        span[1],
                    )
                )
        elif isinstance(node, ast.ClassDef):
            if node is owner:
                # the class which owns the import - its method bodies
                # are excluded separately, unconditionally
                continue
            span = _ast_node_span(node, line_starts)
            if span[0] >= rebind:
                continue
            # the class body is executed at the definition of the
            # class, before the rebinding - only the bodies of its
            # methods and of its nested scopes are deferred
            spans.extend(_class_independent_bodies(node, line_starts))
        elif isinstance(node, ast.GeneratorExp):
            span = _ast_node_span(node, line_starts)
            if span[0] < rebind:
                # the element of the generator is evaluated when the
                # generator is iterated - the whole expression is
                # excluded, conservatively
                spans.append(span)
    return spans


def _alias_rewrite_exclusions(text, alias, clause_start):
    """Return the list of the (start, end) byte spans in the bytes text
    where the alias substitution of _rewrite_alias_scope must not
    apply, sorted and non-overlapping: the spans of the string literals
    of the code, and the spans of the functions and lambdas which bind
    the alias name, as a parameter or as a local variable.  A module
    path inside a string literal - a plain string, a literal chunk of
    an f-string, or a docstring - is the path of the module, not a name
    bound by the aliased import, and the alias is shadowed in a
    function which binds its name, so the substitution must not rewrite
    either to the alias - a module path in the expression part of an
    f-string is code, and stays rewritable: the spans of its
    expressions are carved out of the string spans, because on Python
    before 3.12 the positions of the constant chunks of an f-string
    are not precise, and span the whole f-string.  clause_start is the
    byte offset of the aliased import clause which defines the scope:
    the innermost function containing it is the owner of the scope -
    the import binds the alias in it, e.g. a local import inside the
    function - so it is not one of the functions which shadow the
    alias, even though it binds its name.  The spans of the statements
    from the first rebinding in the import scope after the clause to
    the end of the scope - the end of the text for a module-level
    import, the end of the function which owns a local import - are
    excluded too: the alias is bound to the module of the import only
    until that rebinding - an assignment, a deletion, a definition, an
    import or an except handler of the name in that scope - and a
    reference after it does not resolve to the module anymore, so it
    keeps the qualified collection module path - see
    _scope_rebind_offset.  The bodies of the deferred scopes which are
    defined before the rebinding - the functions and the lambdas, and
    the methods and the nested scopes of the classes - are excluded too
    when a rebinding exists: a deferred body runs when its function is
    invoked, which may be after the rebinding, and the alias is not
    known to still hold the module of the import then, so the
    references in it keep the qualified collection module path, while
    the immediate references which execute before the rebinding - the
    module-level statements between the import and the rebinding, and
    the signatures of the deferred functions, which are evaluated at
    their definition - are still rewritten to the alias - see
    _deferred_body_spans.  The spans are
    identified from the Python syntax of the text, since a textual
    substitution cannot tell the code from the strings in it, nor the
    scopes of the functions from the indentation alone.  The text is
    parsed as the str it decodes to as UTF-8, not as the bytes with the
    coding declaration of the file: the column offsets of the ast are
    UTF-8 byte offsets, so they align with the UTF-8 representation of
    the source which _rewrite_alias_scope edits - the coding
    declaration inside a text which is not its UTF-8 representation
    anymore would decode it differently.  None is returned when the
    text does not parse as Python code - the spans cannot be
    determined, and the substitution applies to the whole lines, as it
    did before."""
    try:
        tree = ast.parse(text.decode("utf-8"))
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return None
    # the names of the parameters and the local variables of the ast
    # are strings - the alias of the import rewrite is the bytes name
    # the pattern substitutes
    if isinstance(alias, bytes):
        alias = alias.decode("utf-8")
    line_starts = []
    pos = 0
    for line in text.split(b"\n"):
        line_starts.append(pos)
        pos += len(line) + 1
    # Locate the scope that owns the import, including class-local imports.
    owner = None
    owner_span = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            span = _ast_node_span(node, line_starts)
            if span[0] <= clause_start < span[1] and (
                owner_span is None or span[1] - span[0] < owner_span[1] - owner_span[0]
            ):
                owner = node
                owner_span = span
    string_spans = []
    # the spans of the expressions of the formatted values - the
    # expression part of an f-string is code, not a string literal: on
    # Python before 3.12 the positions of the constant chunks of an
    # f-string are not precise - they span the whole f-string - so the
    # spans of the expressions are carved out of the string spans; on
    # Python 3.12 and later the chunks have precise positions, and the
    # spans do not overlap - see _subtract_spans
    holes = []
    function_spans = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            string_spans.append(_ast_node_span(node, line_starts))
        elif isinstance(node, ast.FormattedValue):
            holes.append(_ast_node_span(node.value, line_starts))
        elif isinstance(
            node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        ):
            if any(
                isinstance(target, ast.Name)
                and isinstance(target.ctx, ast.Store)
                and target.id == alias
                for generator in node.generators
                for target in ast.walk(generator.target)
            ):
                function_spans.append(_ast_node_span(node, line_starts))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            span = _ast_node_span(node, line_starts)
            if (
                node is not owner
                and not (owner_span and span[0] <= owner_span[0] < span[1])
                and _function_binds_name(node, alias)
            ):
                function_spans.append(span)
        elif isinstance(node, ast.ClassDef) and node is not owner:
            if _scope_rebind_offset(node.body, alias, -1, line_starts) is None:
                continue
            # Class attributes don't shadow the alias inside method bodies
            # or nested class bodies. The definitions themselves can still
            # read class locals (for example through a method default).
            class_span = (
                _ast_node_span(node.body[0], line_starts)[0],
                _ast_node_span(node, line_starts)[1],
            )
            function_spans.extend(
                _subtract_spans(
                    [class_span], _class_independent_bodies(node, line_starts)
                )
            )
    # An import is affected by later bindings in its own scope.
    body = tree.body if owner is None else owner.body
    if isinstance(owner, ast.ClassDef):
        function_spans.extend(_class_independent_bodies(owner, line_starts))
    rebind = _scope_rebind_offset(body, alias, clause_start, line_starts)
    if rebind is not None:
        function_spans.append(
            (rebind, len(text) if owner_span is None else owner_span[1])
        )
        # the bodies of the deferred scopes which are defined before the
        # rebinding - the functions and the lambdas, and the methods and
        # the nested scopes of the classes - are excluded too: a
        # deferred body runs when its function is invoked, which may be
        # after the rebinding, when the alias does not hold the module
        # of the import anymore, so the references in it are not known
        # to resolve through the alias, and they keep the qualified
        # collection module path - see _deferred_body_spans
        function_spans.extend(_deferred_body_spans(tree, owner, rebind, line_starts))
    spans = _subtract_spans(string_spans, holes) + function_spans
    spans.sort()
    merged = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _rewrite_alias_scope(text, orig_module_path, coll_module_path, alias):
    """Rewrite the references to the module of an explicitly aliased
    import - `import ansible.module_utils.MOD as alias`, rewritten to
    `import COLL_MODULE_PATH as alias` - which are within the scope of
    the alias, to the alias: an aliased import binds only the alias, not
    the top-level collection package, so the references rewritten to the
    collection module path - by the additional rewrites, recorded for
    the imports without aliases - would not resolve through it.
    Only the references through the attributes of the module - its path
    followed by a dot, like COLL_MODULE_PATH.run() - are rewritten to
    the alias: a bare reference to the module path could only resolve in
    the source through a name bound by another import - an aliased import
    binds only the alias - so it keeps the collection module path, which
    resolves the same way after the conversion, and so does a module
    path in a string literal - the path of the module, not a name bound
    by the import: the string literals are identified from the Python
    syntax of the file, and a file which does not parse keeps the
    substitution over the whole lines, as it did before - see
    _alias_rewrite_exclusions.  The references inside a function which
    binds the alias name - as a parameter or as a local variable - keep
    the qualified collection module path too: the alias is shadowed
    there, and the qualified path resolves through the top-level
    package of the collection, which another import binds, not through
    the shadowed name.
    The scope of the alias starts at the end of the import statement,
    and ends at the end of the enclosing block - the end of the file for
    a module-level import, the first line indented less than the import
    for a local import.  An import inside the inline suite of a
    compound statement, like `if condition: import ... as alias`, has
    no scope at all: the alias is bound only when the statement runs
    and only within the suite, which ends at the end of the logical
    line - which may span several physical lines by backslash line
    continuations, like `if condition: \\<newline>    import ...`, with
    the import on its own physical line - so
    the references after the line are not guaranteed to be preceded by
    the import - they keep the qualified collection module path.  The
    references to the original module path are
    rewritten too - they are not rewritten by the additional rewrites,
    which are recorded for the imports without aliases only.  The import
    statements within the scope are not rewritten - a module path in an
    import statement is imported, not referenced through the alias.
    A rebinding of the alias name in the scope of the import - an
    assignment, a deletion, a definition, an import or an except
    handler of it, at the module level for a module-level import, or
    in the function which owns a local import - ends the scope too: a
    reference after it does not resolve to the module of the import
    anymore, so it keeps the qualified collection module path, while
    the references between the import and the rebinding are still
    rewritten to the alias - see _alias_rewrite_exclusions.  The
    references in the bodies of the deferred scopes which are defined
    before the rebinding - the functions and the lambdas, and the
    methods and the nested scopes of the classes - keep the qualified
    collection module path too: a deferred body runs when its function
    is invoked, which may be after the rebinding - see
    _alias_rewrite_exclusions.  The exclusion spans are computed from
    the Python syntax of the file - see _alias_rewrite_exclusions -
    whose column offsets are
    UTF-8 byte offsets, while the file may be encoded in another source
    encoding: the substitution is done on a consistent UTF-8
    representation of the text - the module paths and the alias are
    ASCII, so they are found in it the same way - and the result is
    encoded back to the source encoding, so that the spans align with
    the bytes being edited."""
    # the UTF-8 representation of the text, and the encoding to encode
    # the result back to - None when the text is already its UTF-8
    # representation, the common case, or when its source encoding
    # cannot be determined, or it does not decode with it - e.g. it is
    # not valid UTF-8 - in which case the ast parse of the exclusions
    # fails too, and the substitution applies to the whole lines - see
    # _alias_rewrite_exclusions
    original_text = text
    source_encoding = None
    try:
        source_encoding = tokenize.detect_encoding(io.BytesIO(text).readline)[0]
        utf8_text = text.decode(source_encoding).encode("utf-8")
        if utf8_text != text:
            text = utf8_text
    except (SyntaxError, UnicodeDecodeError, LookupError):
        source_encoding = None
    # the aliased import clause - possibly comma-listed, like
    # `import os, COLL_MODULE_PATH as alias`
    clause_re = re.compile(
        re.escape(coll_module_path)
        + rb"\s+as\s+"
        + re.escape(alias)
        + rb"(?![A-Za-z0-9_])"
    )
    clause = clause_re.search(text)
    if clause is None:
        # the aliased import is not in the text - e.g. the rewrite was
        # recorded for a file which shares its content with this one
        return original_text
    line_end = text.find(b"\n", clause.end())
    if line_end < 0:
        # nothing follows the import statement
        return original_text
    # the indentation of the import statement - the scope of a local
    # import ends at the first line indented less than it
    line_start = text.rfind(b"\n", 0, clause.start()) + 1
    line = text[line_start:line_end]
    stripped = line.lstrip(b" \t")
    indent = line[: len(line) - len(stripped)]
    # the import keyword of the import statement which holds the
    # aliased clause: the last `import` keyword before the clause on
    # its line - see IMPORT_KEYWORD_RE
    import_kw = None
    for match in IMPORT_KEYWORD_RE.finditer(text, line_start, clause.start()):
        import_kw = match.start()
    # the start of the logical line which holds the import: a compound
    # statement header may span several physical lines by backslash
    # line continuations, like `if condition: \\\n    import ...`, with
    # the import on its own physical line - the colon of the header is
    # then not on the line of the import, and the inline-suite check
    # below would miss it, so the physical lines of the continuation
    # are walked back and joined for the check.  A comment line cannot
    # continue a logical line - its backslash is a comment character
    logical_start = line_start
    while logical_start > 0:
        prev_end = logical_start - 1
        prev_start = text.rfind(b"\n", 0, prev_end) + 1
        prev_line = text[prev_start:prev_end]
        prev_stripped = prev_line.lstrip(b" \t")
        if (
            prev_stripped
            and not prev_stripped.startswith(b"#")
            and prev_line.rstrip(b" \t\r").endswith(b"\\")
        ):
            logical_start = prev_start
        else:
            break
    # the prefix of the import statement on its logical line - the
    # backslash line continuations are joined, so a colon which ends a
    # compound statement header on an earlier physical line of the
    # logical line is seen
    prefix = text[logical_start:import_kw] if import_kw is not None else b""
    prefix = re.sub(rb"\\\r?\n", b"", prefix).rstrip(b" \t")
    if prefix.endswith(b":"):
        # the import is part of the inline suite of a compound
        # statement, like `if condition: import COLL_MODULE_PATH as
        # alias` - possibly spread over several physical lines by
        # backslash line continuations - the suite ends at the end of
        # the logical line, and the alias
        # is bound only when the statement runs and only within the
        # suite: a reference after the line is not guaranteed to be
        # preceded by the import - a conditional import may not have
        # run at all - so it is not within the scope of the alias, and
        # it keeps the qualified collection module path, which resolves
        # through the top-level package of the collection, bound by the
        # unaliased import, the way the original path resolved in the
        # source.  The references on the line of the import itself are
        # never rewritten - see scope_start below
        return original_text
    scope_end = len(text)
    if indent:
        pos = line_end + 1
        while pos < len(text):
            next_end = text.find(b"\n", pos)
            if next_end < 0:
                next_end = len(text)
            block_line = text[pos:next_end]
            block_stripped = block_line.lstrip(b" \t")
            if block_stripped and not block_stripped.startswith(b"#"):
                block_indent = block_line[: len(block_line) - len(block_stripped)]
                if len(block_indent) < len(indent):
                    scope_end = pos
                    break
            pos = next_end + 1

    # rewrite the references through the attributes of the module - to
    # the original path, and to the collection path, which the
    # additional rewrites may have already substituted for it - to the
    # alias, line by line, skipping the import statements, and applying
    # the substitution only to the code of each line - not to its
    # string literals, which hold the path of the module, not a name
    # bound by the aliased import - see _alias_rewrite_exclusions
    def substitute(segment):
        for module_path in (orig_module_path, coll_module_path):
            pattern = re.compile(re.escape(module_path) + rb"(?=\.)")
            segment = pattern.sub(alias, segment)
        return segment

    # the byte spans of the text where the substitution must not apply
    # - the string literals, and the functions which bind the alias
    # name - None when the text does not parse as Python code, and the
    # spans cannot be determined
    exclusions = _alias_rewrite_exclusions(text, alias, clause.start())
    scope_start = line_end + 1
    lines = text[scope_start:scope_end].split(b"\n")
    line_start = scope_start
    for i, scope_line in enumerate(lines):
        scope_stripped = scope_line.lstrip(b" \t")
        if not (
            scope_stripped.startswith(b"import ") or scope_stripped.startswith(b"from ")
        ):
            if exclusions is None:
                # the text does not parse - the substitution applies to
                # the whole line, as it did before
                lines[i] = substitute(scope_line)
            else:
                # the substitution applies to the parts of the line
                # which are outside the excluded spans - the code
                line_stop = line_start + len(scope_line)
                pos = line_start
                parts = []
                for start, end in exclusions:
                    if end <= line_start or start >= line_stop:
                        continue
                    if start > pos:
                        parts.append(substitute(text[pos:start]))
                    excl_start = max(pos, start)
                    excl_stop = min(end, line_stop)
                    parts.append(text[excl_start:excl_stop])
                    pos = excl_stop
                    if pos >= line_stop:
                        break
                if pos < line_stop:
                    parts.append(substitute(text[pos:line_stop]))
                lines[i] = b"".join(parts)
        line_start += len(scope_line) + 1
    result = text[:scope_start] + b"\n".join(lines) + text[scope_end:]
    if source_encoding is not None:
        # the result is encoded back to the source encoding of the
        # file - it holds the characters of the original text, with the
        # ASCII module paths substituted, so the encoding cannot fail
        result = result.decode("utf-8").encode(source_encoding)
    return result


def rewrite_plugin_imports(
    plugin_files,
    src_path,
    role,
    shared_content=None,
    plugin_roles=None,
    *,
    collisions=None,
):
    """Update the python code in plugin_files, copied from the role at
    src_path (whose name in the collection is role), which imports modules
    in ansible.module_utils, to import them from the collection instead.
    The references to the original ansible.module_utils module paths, in
    the same file or in the other files of the role, are rewritten to the
    collection module paths generated for the imports - the import
    statements are rewritten in a first pass over the files, which
    records the rewrites for the references, and the recorded rewrites
    are applied to all the files in a second pass, after all of them
    were recorded, so that the result does not depend on the order of
    the files.  The explicitly aliased imports keep their aliases
    unchanged - only the module paths are rewritten - and the references
    to their modules which are within the scope of an alias are rewritten
    to the alias, the only name an aliased import binds - see
    _rewrite_alias_scope.
    The import rewriting is role-dependent - the module_utils of each role
    are relocated to a role-specific directory of the collection - so the
    same plugin source may be converted differently for different roles.
    The original content and the ownership of a plugin file are recorded
    by the resolved target of the file - see _plugin_file_key - so that a
    symlink and its target, which are two entry points for the same file,
    share one record: shared_content is a dict which maps the resolved
    targets to the original content of the files - for those files, the
    converted content of this role is computed from the original content,
    because the file may have already been rewritten for another role, or
    for this role through a symlink pointing to it.  The original content
    is recorded at the first read of the file here: all the plugin files
    of all the roles are copied before their rewriting begins - the copy
    does not modify the content, and it reads none of them either, so
    that a plugin which is a symlink to a sub-directory does not fail to
    be read - and a file is written only after its original content was
    recorded, so the first read of a file, by any role, is of its
    original content.
    plugin_roles is a dict which maps the resolved targets of the plugin
    files processed so far to the roles they were rewritten for - when a
    plugin is shared by several roles, a destination which holds the
    conversion of another role is not accepted if the converted content of
    this role differs from it: the conflict is reported, and the version
    of the first role is kept - this is checked before the file is
    written, so that processing a symlink cannot overwrite its target.  A
    plugin with a single name cannot have several destinations in the
    collection - one of the plugins must be renamed."""
    config["src_path"] = src_path
    config["role"] = role
    additional_rewrites = []
    config["additional_rewrites"] = additional_rewrites
    # rewrite the module_utils first, then the other plugins (modules, etc.),
    # as the module_utils may provide the rewrites used by the modules
    module_utils_dir = config["module_utils_dir"]
    plugin_files = sorted(
        plugin_files, key=lambda p: (module_utils_dir not in p.parents, str(p))
    )
    # process each destination file at most once for this role: a symlink
    # and its target are two entry points for the same file, which share
    # the original content and the ownership record - see _plugin_file_key
    processed_keys = set()
    # The import statements are rewritten in a first pass over the files,
    # which records the additional rewrites for the references to the
    # original module paths, and the recorded rewrites are applied to all
    # the files in a second pass, after all of them were recorded, so
    # that the result does not depend on the order of the files: a
    # reference to the original module path, in a string or in a comment,
    # is rewritten whether the file which holds the import of the module
    # is processed before it or after it
    rewrite_files = []
    for full_path in plugin_files:
        if os.path.splitext(full_path.name)[1] != ".py":
            continue
        if full_path.is_symlink() and not full_path.exists():
            # a dangling symlink - e.g. a symlink whose target could not be
            # relocated - see _copy_plugin_file
            logging.warning(
                f"Skipping dangling plugin symlink {full_path} -> "
                f"{os.readlink(full_path)}"
            )
            continue
        if full_path.is_symlink() and not os.path.isfile(full_path):
            # a symlink which resolves to a directory - e.g. a .py-named
            # symlink to a sub-directory of module_utils, copied as a
            # symlink to the relocated sub-directory - see
            # _copy_plugin_file: it is not a Python file, and reading it
            # would fail - only a symlink which resolves to a regular
            # Python file is rewritten, through the link
            logging.debug(f"Skipping plugin symlink to a directory {full_path}")
            continue
        key = _plugin_file_key(full_path)
        if key in processed_keys:
            # the file was already processed for this role through another
            # entry point - e.g. a symlink pointing to it, which was
            # written through
            continue
        processed_keys.add(key)
        # use the original content of the file, keyed by its resolved
        # target: the file may have already been rewritten for another
        # role, or for this role through a symlink pointing to it - the
        # original content is recorded at the first read of the file
        # here, after the file-type checks above: all the plugin files
        # are copied before the rewriting begins, and a file is written
        # only after its content was recorded, so the first read of a
        # file, by any role, is of its original content; the source of
        # the file in this conversion is recorded by its copy - see
        # _record_plugin_source - and it is read first: the destination
        # of a plugin shared with a role of another conversion holds
        # the rewritten output of that role, not the original content
        if shared_content is not None and key in shared_content:
            text = shared_content[key]
        else:
            text = None
            sources = config.get("plugin_sources")
            if sources is not None and full_path in sources:
                try:
                    text = sources[full_path].read_bytes()
                except OSError:
                    # the source cannot be read - e.g. it was removed
                    # from the source tree after the copy - fall back
                    # to the file at the destination
                    text = None
            if text is None:
                text = full_path.read_bytes()
            if shared_content is not None:
                shared_content[key] = text
        # the alias rewrites of the explicitly aliased imports of this
        # file - see import_replace - applied to this file only, within
        # the scope of each alias - see _rewrite_alias_scope
        config["alias_rewrites"] = []
        # the plain-import pass applies only to the actual import
        # statements of the file - not to import-like text inside a
        # string, a comment or an f-string - when the file tokenizes as
        # Python code - see _import_statement_offsets; a file which
        # does not tokenize keeps the pattern applied to every match,
        # as it did before
        import_offsets = _import_statement_offsets(text)

        def gated_import_replace(match):
            if import_offsets is None or match.start() in import_offsets:
                return import_replace(match)
            return match.group(0)

        new_text = IMPORT_RE.sub(gated_import_replace, text)
        new_text = _rewrite_root_from_imports(new_text)
        new_text = FROM_RE.sub(from_replace, new_text)
        rewrite_files.append((full_path, key, text, new_text, config["alias_rewrites"]))
    for full_path, key, text, new_text, alias_rewrites in rewrite_files:
        # Rewrite the remaining references to the original module paths
        # (e.g. in strings, or in import statements not rewritten above,
        # like `import os, ansible.module_utils.ROLE.util as util`) to the
        # collection module path - the name bound by the import generated
        # for the path, which the references resolve through.  The
        # references within the scope of the alias of an explicitly
        # aliased import are rewritten to the alias instead - the only
        # name an aliased import binds - and the ` as alias` parts of the
        # explicitly aliased imports are preserved unchanged.
        for orig_module_path, coll_module_path in additional_rewrites:
            # rewrite the references to the complete module name only: a
            # longer identifier which continues with an identifier
            # character, like the underscore in util_extra for util, is a
            # different module, not a reference to this one, while a dot
            # after the module name, like in util.run(), references an
            # attribute of the module and is rewritten
            pattern = re.compile(re.escape(orig_module_path) + rb"(?![A-Za-z0-9_])")
            new_text = pattern.sub(coll_module_path, new_text)
        for orig_module_path, coll_module_path, alias in alias_rewrites:
            new_text = _rewrite_alias_scope(
                new_text, orig_module_path, coll_module_path, alias
            )

        if plugin_roles is not None:
            prev_role = plugin_roles.get(key)
            if prev_role is not None:
                # the plugin is shared with another role of this
                # conversion - the file holds the conversion of that role,
                # whether it was written through this path or through a
                # symlink pointing to it: accept the shared destination
                # only if the converted content of this role is the same -
                # this is checked before the file is written, so that
                # processing a symlink cannot overwrite its target
                if new_text != full_path.read_bytes():
                    # a plugin conflict - reported at the error level, so
                    # that it is visible at the default CLI log level too
                    _report_plugin_collision(
                        f"Plugin {full_path} has the same content in the "
                        f"roles {prev_role} and {role}, but their imports "
                        "are rewritten differently, because each role has "
                        "its own module_utils - keeping the version from "
                        f"{prev_role}; one of the plugins must be renamed",
                        collisions,
                    )
                continue
        if text != new_text:
            logging.info("Rewriting imports for {}".format(full_path))
            _write_plugin_bytes(full_path, new_text)
        if plugin_roles is not None:
            # the plugin is processed for this role, even if it did not
            # need any rewriting - its content is the conversion of this
            # role, and a conflict with another role is detected above
            plugin_roles[key] = role


def cleanup_symlinks(path, role, rmlist):
    """
    Clean up symlinks in tests/roles
    """
    if path.exists():
        nodes = sorted(list(path.rglob("*")), reverse=True)
        for node in nodes:
            for item in rmlist:
                if item == node.name:
                    if node.is_symlink():
                        node.unlink()
            if (
                node.is_dir()
                and (
                    r"linux-system-roles." + role == node.name
                    or (role == "sshd" and node.name == "ansible-sshd")
                )
                and not any(node.iterdir())
            ):
                node.rmdir()
        roles_dir = path / "roles"
        if roles_dir.exists():
            for sr in roles_dir.iterdir():
                if sr.is_symlink():
                    sr.unlink()
            if not any(roles_dir.iterdir()):
                roles_dir.rmdir()


class ModuleUtilsParts(list):
    """The module_utils parts of the converted collection - the list of
    the parts of each utility file, see gather_module_utils_parts - which
    retains the source-role ownership of the parts: the flat module_utils
    files of a role are relocated to its role-specific directory of the
    collection, while the module_utils sub-directories are relocated to
    the shared collection module_utils, so that the utilities combined
    from the several roles of the conversion keep the record of the role
    each of them was provided by - see owner().  The membership tests of
    the parts - `parts in module_utils` - keep working as for a plain
    list."""

    def __init__(self, parts_roles=None):
        super().__init__()
        # maps the parts of each utility file - as a tuple - to the name
        # of the role which provided it, or to None for the parts which
        # no single role owns: the shared module_utils sub-directories
        self.parts_roles = parts_roles if parts_roles is not None else {}

    def owner(self, parts):
        """Return the name of the role which provided the given
        module_utils parts - a list of the name components of a utility
        file - or None when no single role owns them: the shared
        module_utils sub-directories, or parts which are not in the
        inventory at all."""
        return self.parts_roles.get(tuple(parts))


def gather_module_utils_parts(module_utils_dir, flat_utility_owners=None):
    """Inventory the converted utilities, with ownership set by the copy layout."""
    module_utils = ModuleUtilsParts()
    if flat_utility_owners is None:
        flat_utility_owners = {}

    def add_parts(parts, entry):
        key = tuple(parts)
        if key not in module_utils.parts_roles:
            module_utils.append(parts)
            module_utils.parts_roles[key] = flat_utility_owners.get(entry)

    collection_root = module_utils_dir.parent.parent.resolve()

    def walk(path, ancestors):
        for entry in path.iterdir():
            if entry.is_symlink():
                try:
                    resolved = entry.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if resolved.is_dir() and (
                    collection_root not in resolved.parents or resolved in ancestors
                ):
                    continue
            else:
                resolved = entry
            parts = list(map(os.fsencode, entry.relative_to(module_utils_dir).parts))
            if resolved.is_dir():
                if entry.is_symlink():
                    add_parts(parts, entry)
                walk(entry, ancestors | {resolved.resolve()})
            elif entry.suffix == ".py":
                parts[-1] = parts[-1][:-3]
                if parts[-1] == b"__init__":
                    parts.pop()
                add_parts(parts, entry)

    if (
        module_utils_dir.is_dir()
        and collection_root in module_utils_dir.resolve().parents
    ):
        walk(module_utils_dir, {module_utils_dir.resolve()})
    return module_utils


def _import_statement_offsets(text):
    """Return the set of the byte offsets of the `import` keywords
    which start an actual plain import statement in the Python source
    text - the keyword at the start of a statement: at the beginning of
    a logical line, after the semicolon of a preceding simple
    statement, or after the colon of the inline suite of a compound
    statement - so that the plain-import rewrite applies only to the
    actual import statements, not to import-like text inside a string
    literal, a comment or an f-string, or after an attribute - see
    rewrite_plugin_imports.  None is returned when the text does not
    tokenize as Python code, or when its source encoding is not
    byte-compatible with the offsets - the rewrite then applies to
    every match of the pattern, as it did before."""
    try:
        encoding = tokenize.detect_encoding(io.BytesIO(text).readline)[0]
        source = text.decode(encoding)
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (
        SyntaxError,
        UnicodeError,
        LookupError,
        tokenize.TokenError,
        IndentationError,
    ):
        return None
    if "\n".encode(encoding) != b"\n" or source.encode(encoding) != text:
        # the offsets are computed for an encoding in which a newline
        # and the source itself round-trip to the original bytes - e.g.
        # not for an encoding which adds a byte-order mark to every
        # encoded string
        return None
    lines = source.split("\n")
    # the byte offset of the start of each line
    line_starts = [0]
    for line in lines:
        line_starts.append(line_starts[-1] + len(line.encode(encoding)) + 1)
    offsets = set()
    # the string of the significant token which precedes the current
    # one - None at the start of a logical line: an `import` keyword
    # starts a statement only there, or after the semicolon of a
    # preceding simple statement, or after the colon of the inline
    # suite of a compound statement
    prev = None
    for token in tokens:
        if token.type in (
            tokenize.NL,
            tokenize.COMMENT,
            tokenize.INDENT,
            tokenize.DEDENT,
        ):
            continue
        if token.type == tokenize.NEWLINE:
            prev = None
            continue
        if (
            token.type == tokenize.NAME
            and token.string == "import"
            and prev in (None, ";", ":")
        ):
            row, col = token.start
            offsets.add(
                line_starts[row - 1] + len(lines[row - 1][:col].encode(encoding))
            )
        prev = token.string
    return offsets


def import_replace(match):
    """
    If 'import ansible.module_utils.something ...' matches,
    'import ansible_collections.NAMESPACE.COLLECTION.plugins.module_utils.something ...'
    is returned to replace.  Each clause of a comma-separated import is
    resolved independently against the utility inventory - the clauses
    which are not ansible.module_utils module paths, e.g. the `os` of
    `import os, ansible.module_utils.util0 as util`, are left unchanged -
    and a multiline import, spread over several lines by backslash line
    continuations, is parsed as one complete statement.  An import
    without an alias stays without an alias, whether the module is in
    the module_utils of the role being converted, or in the module_utils
    of another role of the collection, referenced by its role-qualified
    path: the import binds the top-level collection package, and the
    rewrite recorded for the subsequent references to the original
    module path is the collection module path, which the references
    resolve through - the paths are distinct, so the references of
    several such imports cannot collide, unlike aliases derived from the
    basenames of the modules.  A bare module name is resolved against
    the module_utils of the role being converted first - see
    gather_module_utils_parts, which retains the ownership of each part:
    a bare name is qualified with the role only when the source role
    contains the corresponding flat module_utils .py file, which is
    relocated to its role-specific directory of the collection, and a
    bare name which the role provides neither as a flat .py file nor as
    a module_utils sub-directory is left unchanged, so that it is not
    resolved against a utility of another role by its bare name - an
    external ansible.module_utils module keeps its original path - the
    module_utils of another role are referenced only explicitly, by
    their role-qualified dotted path, which is resolved against the
    whole inventory of the converted tree.  A trailing comment is not an
    alias: it is preserved in the returned import, and an import with a
    comment but without an alias is recorded like an unaliased import,
    so that the later uses of the module path are updated.  Explicitly
    aliased imports are not recorded in the additional rewrites, so that
    their ` as alias` parts are preserved unchanged - instead, the alias
    is recorded with the original and the collection module paths, so
    that the references to the module which are within the scope of the
    alias are rewritten to the alias - the only name an aliased import
    binds - see _rewrite_alias_scope.
    """
    _src_path = config["src_path"]
    _namespace = config["namespace"]
    _collection = config["collection"]
    _role = config["role"]
    _module_utils = config["module_utils"]
    _additional_rewrites = config["additional_rewrites"]
    # the clause list of the import statement: the module paths, with
    # their optional ` as alias` parts, separated by commas, possibly
    # spread over several lines by backslash line continuations, and
    # the trailing comment, which is not part of the statement
    clauses_text = match.group(2)
    comment = match.group(3)
    if comment is None:
        comment = b""
    else:
        # the whitespace which separated the comment from the clause
        # list is at the end of the clause list - use it to separate the
        # comment from the last clause of the rewritten import
        stripped_len = len(clauses_text.rstrip(b" \t\r"))
        sep = clauses_text[stripped_len:]
        if sep:
            comment = sep + comment
        clauses_text = clauses_text[:stripped_len]
    # the backslash line continuations are joined, so that the whole
    # multiline statement is parsed as one
    clauses_text = re.sub(rb"\\\r?\n", b" ", clauses_text)
    new_clauses = []
    changed = False
    for clause in clauses_text.split(b","):
        clause = clause.strip()
        if not clause.startswith(b"ansible.module_utils."):
            # not an ansible.module_utils module path - e.g. the `os` of
            # `import os, ansible.module_utils.util0 as util`, or a name
            # of a from-import, whose `import` keyword matched - left
            # unchanged
            new_clauses.append(clause)
            continue
        # the module path, and the rest of the clause after it: an
        # actual ` as alias` part, or anything else which may follow the
        # module path - preserved verbatim in the rewritten clause
        tokens = clause.split(None, 1)
        module_path = tokens[0]
        rest = tokens[1] if len(tokens) > 1 else b""
        # the module path below the ansible.module_utils. prefix, which
        # is resolved against the utility inventory
        prefix_len = len(b"ansible.module_utils.")
        util_path = module_path[prefix_len:]
        match_group3 = util_path
        parts = util_path.split(b".")
        if len(parts) == 1:
            # A bare module name is resolved against the module_utils of
            # the role being converted first - see
            # gather_module_utils_parts, which retains the ownership of
            # each part: a flat utility file of the role is relocated to
            # its role-specific directory of the collection, so the name
            # is qualified with the role - a name which the role does
            # not provide is left unchanged, so that it is not resolved
            # against a utility of another role by its bare name; the
            # module_utils of another role are referenced only
            # explicitly, by their role-qualified dotted path, which the
            # inventory check below resolves against the whole
            # inventory.  A sub-directory of the module_utils of the
            # role is relocated to the shared collection module_utils,
            # and keeps its bare name.
            src_module_path = _src_path / "module_utils" / util_path.decode("utf-8")
            if not src_module_path.is_dir():
                if not Path(str(src_module_path) + ".py").exists():
                    # the role provides neither a flat .py file nor a
                    # sub-directory of that name - an external
                    # ansible.module_utils module, or a name the source
                    # role does not use at all - left unchanged
                    new_clauses.append(clause)
                    continue
                match_group3 = (_role + "." + util_path.decode("utf-8")).encode()
                parts = match_group3.split(b".")
        if parts not in _module_utils:
            # the clause does not resolve - an external
            # ansible.module_utils module, or a module of another role
            # referenced by its bare name - left unchanged
            new_clauses.append(clause)
            continue
        # the rest of the clause after the module path: an actual
        # ` as alias` part - a comment is not part of it, it is captured
        # separately above - and is not an alias when it does not match
        alias_match = IMPORT_ALIAS_RE.match(rest) if rest else None
        coll_module_path = b"ansible_collections.%s.%s.plugins.module_utils.%s" % (
            bytes(_namespace, "utf-8"),
            bytes(_collection, "utf-8"),
            match_group3,
        )
        if alias_match is None:
            # an import without an alias - it stays without an alias,
            # whether the module is in the module_utils of the role being
            # converted, or in the module_utils of another role of the
            # collection, referenced by its role-qualified path: the
            # import binds the top-level collection package, and the
            # qualified references to the original module path are
            # rewritten to the collection module path, which they
            # resolve through - the paths are distinct, so the
            # references of several such imports cannot collide, unlike
            # aliases derived from the basenames of the modules.
            # Retain the original import path, and the name which the
            # rewritten import binds, so that the subsequent references
            # to the original module path can be rewritten to a name
            # they resolve through - see rewrite_plugin_imports.
            _additional_rewrites.append(
                (b"ansible.module_utils.%s" % util_path, coll_module_path)
            )
        else:
            # an explicitly aliased import - its ` as alias` part is
            # preserved unchanged, and the references to its module
            # which are within the scope of the alias are rewritten to
            # the alias - the only name an aliased import binds - see
            # rewrite_plugin_imports and _rewrite_alias_scope
            config["alias_rewrites"].append(
                (
                    b"ansible.module_utils.%s" % util_path,
                    coll_module_path,
                    alias_match.group(1),
                )
            )
        new_clauses.append(coll_module_path + (b" " + rest if rest else b""))
        changed = True
    if not changed:
        # no clause was resolved - an import of the modules of another
        # package, or a from-import, whose `import` keyword matched, or
        # an import of external ansible.module_utils modules - left
        # unchanged
        return match.group(0)
    return b"%s %s%s" % (match.group(1), b", ".join(new_clauses), comment)


def get_candidates(parts3, parts5):
    from_file0 = config["dest_path"] / "plugins" / "module_utils"
    for p3 in parts3:
        from_file0 = from_file0 / p3.decode("utf-8")
    from_file1 = from_file0
    for p5 in parts5:
        from_file1 = from_file1 / p5.decode("utf-8").strip(", ")
    from_file0 = Path(str(from_file0) + ".py")
    lfrom_file0 = Path(str(from_file0).lower())
    from_file1 = Path(str(from_file1) + ".py")
    lfrom_file1 = Path(str(from_file1).lower())
    return from_file0, lfrom_file0, from_file1, lfrom_file1


def _module_util_pkg(util_name):
    """Return the collection package which util_name - a name of the
    import list of a root-level `from ansible.module_utils import ...`
    import of a plugin of the source role being converted - is resolved
    to:
    - the role-specific collection package
      ansible_collections.NAMESPACE.COLLECTION.plugins.module_utils.ROLE,
      if util_name is a utility file directly in the module_utils dir of
      the role, copied to plugins/module_utils/ROLE/util_name
    - the shared collection module_utils package
      ansible_collections.NAMESPACE.COLLECTION.plugins.module_utils, if
      util_name is a module_utils sub-directory of the role, copied to
      plugins/module_utils/util_name, which is shared by the roles of
      the collection
    - None otherwise: util_name is an external ansible.module_utils
      utility (e.g. basic), which is imported from the original path
    The delimiters of the import list, and the alias of an aliased name,
    are not part of the name - they are removed before the name is
    matched against the module_utils of the role."""
    _src_path = config["src_path"]
    _role = config["role"]
    _module_utils = config["module_utils"]
    # the alias of an aliased name, and the delimiters of the import
    # list, are not part of the name
    util_name = util_name.split(b" as ")[0].strip(b" \t\r\n,()")
    if not util_name:
        return None
    name_parts = util_name.split(b".")
    src_module_path = _src_path / "module_utils" / util_name.decode("utf-8")
    if not src_module_path.is_dir() and Path(str(src_module_path) + ".py").exists():
        # a utility file directly in the module_utils dir of the role,
        # copied to plugins/module_utils/ROLE/util_name
        if [bytes(_role, "utf-8")] + name_parts in _module_utils:
            return b"ansible_collections.%s.%s.plugins.module_utils.%s" % (
                bytes(config["namespace"], "utf-8"),
                bytes(config["collection"], "utf-8"),
                bytes(_role, "utf-8"),
            )
    if src_module_path.is_dir() and name_parts in _module_utils:
        # a module_utils sub-directory of the role, copied to
        # plugins/module_utils/util_name, which is shared by the roles
        # of the collection
        return b"ansible_collections.%s.%s.plugins.module_utils" % (
            bytes(config["namespace"], "utf-8"),
            bytes(config["collection"], "utf-8"),
        )
    return None


COMPOUND_KEYWORDS = frozenset(
    (
        "async",
        "class",
        "def",
        "elif",
        "else",
        "except",
        "finally",
        "for",
        "if",
        "try",
        "while",
        "with",
    )
)


def _logical_line_starts_compound(tokens, index):
    """Return True when the statement at the token index sits in the
    inline suite of a compound statement: the logical line which holds
    the statement starts with the keyword of a compound statement, and
    its suite follows the header colon on the same logical line - the
    suite may be spread over several physical lines by backslash
    continuations.  The imports of such a suite must not be split with
    a newline: the newline would end the suite - and break a backslash
    continuation of it - so they are separated with a semicolon - see
    _rewrite_root_from_imports."""
    start = index
    while start > 0 and tokens[start - 1].type != tokenize.NEWLINE:
        start -= 1
    for token in tokens[start:index]:
        if token.type in (tokenize.NAME, tokenize.OP):
            return token.type == tokenize.NAME and token.string in COMPOUND_KEYWORDS
    return False


def _rewrite_root_from_imports(text):
    """Rewrite complete root imports using Python token boundaries."""
    if b"module_utils" not in text:
        return text
    try:
        encoding = tokenize.detect_encoding(io.BytesIO(text).readline)[0]
        source = text.decode(encoding)
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (SyntaxError, UnicodeError, LookupError, tokenize.TokenError):
        return text

    lines = source.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)

    def offset(position):
        row, col = position
        return starts[row - 1] + col

    edits = []
    header = ["from", "ansible", ".", "module_utils", "import"]
    for i, token in enumerate(tokens):
        if token.type != tokenize.NAME or token.string != "from":
            continue
        last = i + len(header)
        if [part.string for part in tokens[i:last]] != header:
            continue
        start = offset(token.start)
        package_start = offset(tokens[i + 1].start)
        package_end = offset(tokens[i + 3].end)
        if last >= len(tokens):
            continue
        list_start = offset(tokens[last].start)
        depth = 0
        end = list_start
        for index in range(last, len(tokens)):
            part = tokens[index]
            if part.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                break
            if part.type == tokenize.OP:
                if part.string == "(":
                    depth += 1
                elif part.string == ")":
                    depth -= 1
                elif part.string == ";" and not depth:
                    break
            if part.type == tokenize.COMMENT and not depth:
                break
            end = offset(part.end)
        if end <= list_start or depth:
            continue
        line_start = starts[token.start[0] - 1]
        indent = source[line_start:start]
        replacement = _resolve_root_from_import(source[list_start:end].encode("utf-8"))
        if replacement is None:
            continue
        if isinstance(replacement, bytes):
            # A single package: preserve the original import list and spacing.
            edits.append((package_start, package_end, replacement.decode("utf-8")))
        else:
            newline = "\r\n" if lines[token.start[0] - 1].endswith("\r") else "\n"
            # the separator of the split imports: a semicolon when the
            # import is in the inline suite of a compound statement -
            # whether on the same line as its header, which the
            # non-whitespace indent before the import shows, or spread
            # over several lines by a backslash continuation, which the
            # logical line of the import shows - see
            # _logical_line_starts_compound; a newline and the indent
            # for a genuinely indented block
            sep = (
                "; "
                if indent.strip() or _logical_line_starts_compound(tokens, i)
                else newline + indent
            )
            comment_sep = " " if source.startswith("#", end) else ""
            edits.append((start, end, sep.join(replacement) + comment_sep))
    if not edits:
        return text
    result = []
    pos = 0
    for start, end, replacement in edits:
        result.extend((source[pos:start], replacement))
        pos = end
    return ("".join(result) + source[pos:]).encode(encoding)


def _resolve_root_from_import(import_list):
    """Return a replacement package or split imports in source order."""
    original_package = b"ansible.module_utils"
    # parse the import list, name by name - the parentheses of the
    # parenthesized form are not part of the names
    names_list = import_list
    if names_list.startswith(b"("):
        names_list = names_list[1:]
        if names_list.endswith(b")"):
            names_list = names_list[:-1]
    # a `#` starts a comment anywhere in an import list - also inside
    # the parenthesized form: the comments are removed first, so that
    # the names are separated only on the commas of the list - the
    # syntactic separator tokens - and never on the commas inside a
    # comment - e.g. a comment `Note, not another import` must not be
    # treated as an imported name
    names_list = b"\n".join(line.split(b"#")[0] for line in names_list.split(b"\n"))
    # a backslash at the end of a line continues the import list on the
    # next line - the continuations are joined, so that the whole
    # multiline statement is parsed as one
    names_list = re.sub(rb"\\\r?\n", b"", names_list)
    # the names are grouped in the source order: only the adjacent names
    # which are resolved to the same package are grouped in one import -
    # `from ... import a, b` binds a and b in the source order, so the
    # rewritten imports are emitted in the source order of the names:
    # regrouping all the names by their package, in a fixed package
    # order, could reorder them and change the binding - e.g. a repeated
    # alias would bind the name of a different import than in the source
    runs = []
    for item in names_list.split(b","):
        # an item may be spread over several lines - the newlines of the
        # parenthesized form - and may have an alias: the whitespace
        # around the name and its alias is not part of it, and the item,
        # including its alias, is preserved verbatim in the rewritten
        # import
        name = b" ".join(item.split())
        if not name:
            continue
        dest_pkg = _module_util_pkg(name)
        if dest_pkg is None:
            # an external ansible.module_utils utility (e.g. basic) - it
            # is imported from the original path
            dest_pkg = original_package
        if runs and runs[-1][0] == dest_pkg:
            runs[-1][1].append(name)
        else:
            runs.append((dest_pkg, [name]))
    if all(pkg == original_package for pkg, _ in runs):
        return None
    if len(runs) == 1:
        return runs[0][0]
    return [
        "from {} import {}".format(
            pkg.decode("utf-8"), b", ".join(names).decode("utf-8")
        )
        for pkg, names in runs
    ]


def from_replace(match):
    """
    case 1:
    If it matches:
      from ansible.module_utils.ROLE.somedir import module
    and if plugins/module_utils/ROLE/somedir/module.py does not exist
    in the converted tree,
    'from ansible_collections.NAMESPACE.COLLECTION.plugins.module_utils.ROLE.somedir.__init__ import module'
    is returned to replace.

    case 2:
    If it matches:
      from ansible.module_utils.ROLE.subdir.something import (\n
    and if plugins/module_utils/ROLE/subdir/something.py exists in the
    converted tree,
    'from ansible_collections.NAMESPACE.COLLECTION.plugins.module_utils.ROLE.subdir.something import (\n'
    is returned to replace.

    case 3:
    The root-level `from ansible.module_utils import ...` imports (no
    module path after ansible.module_utils) are not matched by FROM_RE,
    which requires a module path, and are not handled here: each name of
    their import list is resolved independently by _rewrite_root_from_imports,
    which is applied to the files before from_replace and keeps the sole
    responsibility for the root-level imports - see
    rewrite_plugin_imports.  This is what keeps a name of a root-level
    import list which resolves to an external ansible utility in the
    source - e.g. basic - from being redirected to the collection
    module_utils by from_replace, even when a module_utils
    sub-directory of the same name, provided by another role of the
    collection, is present in the converted tree.

    case 4:
    A dotted import is resolved against the module_utils of the role
    being converted first - see gather_module_utils_parts, which
    retains the ownership of each part: a bare module name is qualified
    with the role only when the source role contains the corresponding
    flat module_utils .py file, and a bare name which the role provides
    neither as a flat .py file nor as a module_utils sub-directory is
    left unchanged, so that it is not resolved against a utility of
    another role by its bare name - an external ansible.module_utils
    module keeps its original path, even when a module_utils
    sub-directory of the same name, provided by another role of the
    collection, is present in the converted tree, and a name of the
    import list which matches a module_utils part of the converted tree
    does not redirect the module path to the collection; the
    module_utils of another role are referenced only explicitly, by
    their role-qualified dotted path, which is resolved against the
    whole inventory of the converted tree, preserving the reference.  A
    bare name which is a sub-directory of the module_utils of the role
    keeps its bare name: the sub-directories are relocated to the
    shared collection module_utils.  This is what keeps a dotted import
    of an external ansible utility - e.g. basic - in the source, even
    when a module_utils sub-directory of the same name, provided by
    another role of the collection, is present in the converted tree.

    Legend:
    - group1 - from
    - group2 - ansible.module_utils.
    - group3 - name
    - group4 - ( if any
    - group5 - identifier
    """
    _src_path = config["src_path"]
    _namespace = config["namespace"]
    _collection = config["collection"]
    _role = config["role"]
    _module_utils = config["module_utils"]
    # FROM_RE requires a module path after ansible.module_utils - group3
    # is always present - see case 3 above
    parts3 = match.group(3).split(b".")
    try:
        parts5 = match.group(5).split(b".")
    except AttributeError:
        parts5 = []
    # parts3 (e.g., [b'ROLE', b'subdir', b'module']) matches one module_utils or
    # size of parts3 is 1 (e.g., [b'module']), in this case, module.py was moved
    # to ROLE/module.py or module is a dir.
    # If latter, match.group(3) has to be converted to b'ROLE.module'.
    match_group3 = match.group(3)
    if len(parts3) == 1:
        # A bare module name is resolved against the module_utils of the
        # role being converted first - see gather_module_utils_parts,
        # which retains the ownership of each part: a flat utility file
        # of the role is relocated to its role-specific directory of the
        # collection, so the name is qualified with the role - a name
        # which the role does not provide is left unchanged, so that it
        # is not resolved against a utility of another role by its bare
        # name; the module_utils of another role are referenced only
        # explicitly, by their role-qualified dotted path, which the
        # checks below resolve against the whole inventory.  A
        # sub-directory of the module_utils of the role is relocated to
        # the shared collection module_utils, and keeps its bare name.
        src_module_path = _src_path / "module_utils" / match.group(3).decode("utf-8")
        if not src_module_path.is_dir():
            if not Path(str(src_module_path) + ".py").exists():
                # the role provides neither a flat .py file nor a
                # sub-directory of that name - an external
                # ansible.module_utils module, or a name the source role
                # does not use at all - the import is left unchanged: a
                # name of its import list which matches a module_utils
                # part of the converted tree must not redirect the
                # module path to the collection
                return match.group(0)
            match_group3 = (_role + "." + match.group(3).decode("utf-8")).encode()
            parts3 = match_group3.split(b".")
    if parts3 in _module_utils:
        from_file0, lfrom_file0, from_file1, lfrom_file1 = get_candidates(
            parts3, parts5
        )
        if (
            from_file0.is_file()
            or from_file1.is_file()
            or lfrom_file0.is_file()
            or lfrom_file1.is_file()
        ):
            return (
                b"%s ansible_collections.%s.%s.plugins.module_utils.%s import %s%s%s"
                % (
                    match.group(1),
                    bytes(_namespace, "utf-8"),
                    bytes(_collection, "utf-8"),
                    match_group3,
                    match.group(4),
                    match.group(5),
                    match.group(6),
                )
            )
        else:
            return (
                b"%s ansible_collections.%s.%s.plugins.module_utils.%s.__init__ import %s%s%s"
                % (
                    match.group(1),
                    bytes(_namespace, "utf-8"),
                    bytes(_collection, "utf-8"),
                    match_group3,
                    match.group(4),
                    match.group(5),
                    match.group(6),
                )
            )
    return match.group(0)


def add_rolename(filename, rolename):
    """
    A file with an extension, e.g., README.md is converted to README-rolename.md
    A file with no extension, e.g., LICENSE is to LICENSE-rolename
    """
    if filename.find(".", 1) > 0:
        with_rolename = re.sub(
            r"([\w\d_\.]+)(\.)([\w\d]*)",
            r"\1" + "-" + rolename + r"\2" + r"\3",
            filename,
        )
    else:
        with_rolename = filename + "-" + rolename
    return with_rolename


def process_ansible_lint(extra, dest, new_role):
    """Fixup paths to refer to collection."""
    yml = YAML(typ="rt")
    yml.default_flow_style = False
    yml.preserve_quotes = True
    yml.width = 1024
    yml.explicit_start = True

    with open(extra) as af_src:
        ansible_lint = yml.load(af_src)
        yml.indent(mapping=2, sequence=4, offset=2)
        with open(dest, "w") as af_dest:
            for key, items in list(ansible_lint.items()):
                if key == "exclude_paths":
                    for idx, item in list(enumerate(items)):
                        if item.startswith("tests/"):
                            new_item = item.replace("tests/", "tests/" + new_role + "/")
                        else:
                            # make relative to collection role
                            new_item = "roles/" + new_role + "/" + item
                        ansible_lint["exclude_paths"][idx] = new_item
            yml.dump(ansible_lint, af_dest)


config = {}


# if the role contains subroles, and a subrole includes another subrole like
# mainrole/roles/subroleA/tasks/main.yml:
# include_role:
#   name: subroleB
# we want to convert this to the collection format
# include_role:
#   name: NAMESPACE.COLLECTION.private_mainrole_subrole_subroleB
def add_subrole_mappings(
    extra_mapping, src_path, namespace, collection, subrole_prefix, replace_dot
):
    """Map source subroles to their names in the collection."""
    subroles_dir = src_path / "roles"
    if not subroles_dir.is_dir():
        return

    mapped_roles = {mapping["src_name"]["role"] for mapping in extra_mapping}
    for subrole in sorted(subroles_dir.iterdir()):
        if not subrole.is_dir() or subrole.name in mapped_roles:
            continue
        dest_role = subrole.name.replace(".", replace_dot)
        if subrole_prefix and not dest_role.startswith(subrole_prefix):
            dest_role = subrole_prefix + dest_role
        extra_mapping.append(
            {
                "src_name": {"src_owner": None, "role": subrole.name},
                "dest_name": {
                    "dest_prefix": namespace + "." + collection + ".",
                    "role": dest_role,
                },
            }
        )


def role2collection():
    HOME = os.environ.get("HOME")
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--namespace",
        type=str,
        default=os.environ.get("COLLECTION_NAMESPACE", "fedora"),
        help="Collection namespace; default to fedora",
    )
    parser.add_argument(
        "--collection",
        type=str,
        default=os.environ.get("COLLECTION_NAME", "linux_system_roles"),
        help="Collection name; default to linux_system_roles",
    )
    parser.add_argument(
        "--dest-path",
        type=Path,
        default=os.environ.get("COLLECTION_DEST_PATH", HOME + "/.ansible/collections"),
        help="Path to parent of collection where role should be migrated; default to ${HOME}/.ansible/collections",
    )
    parser.add_argument(
        "--tests-dest-path",
        type=Path,
        default=os.environ.get("COLLECTION_TESTS_DEST_PATH", None),
        help="Path to parent of tests directory in which rolename directory is created and test scripts are copied to the directory; default to DEST_PATH/NAMESPACE/COLLECTION",  # noqa:E501
    )
    parser.add_argument(
        "--src-path",
        type=Path,
        default=os.environ.get("COLLECTION_SRC_PATH", HOME + "/linux-system-roles"),
        help="Path to the parent directory of the source role; default to ${HOME}/linux-system-roles",
    )
    parser.add_argument(
        "--src-owner",
        type=str,
        default=os.environ.get("COLLECTION_SRC_OWNER", ""),
        help='Owner of the role in github. If the parent directory name in SRC_PATH is not the github owner, may need to set to it, e.g., "linux-system-roles"; default to the parent directory of SRC_PATH',  # noqa:E501
    )
    parser.add_argument(
        "--role",
        type=str,
        default=os.environ.get("COLLECTION_ROLE"),
        help="Role to convert to collection",
    )
    parser.add_argument(
        "--new-role",
        type=str,
        default=os.environ.get("COLLECTION_NEW_ROLE"),
        help="Role to convert to collection; specify if different from the original role; default to the value of '--role'.",  # noqa:E501
    )
    parser.add_argument(
        "--replace-dot",
        type=str,
        default=os.environ.get("COLLECTION_REPLACE_DOT", "_"),
        help=(
            "If sub-role name contains dots, replace them with the specified value; "
            "default to '_'"
        ),
    )
    parser.add_argument(
        "--subrole-prefix",
        type=str,
        default=os.environ.get("COLLECTION_SUBROLE_PREFIX", ""),
        help=(
            "If sub-role name does not start with the specified value, "
            "change the name to start with the value; default to an empty string"
        ),
    )
    parser.add_argument(
        "--readme",
        type=Path,
        default=os.environ.get("COLLECTION_README", None),
        help="Path to the readme file used in top README.md",
    )
    parser.add_argument(
        "--extra-mapping",
        type=str,
        default=os.environ.get("COLLECTION_EXTRA_MAPPING", ""),
        help=(
            "This is a comma delimited list of extra mappings to apply when "
            "converting the files - this replaces the given role name with "
            "collection format with the optional given namespace and collection "
            "as well as the given FQCN with other FQCN. In addition, if 'fedora."
            "linux_system_roles:NAMESPACE.COLLECTION' is in the mapping, "
            "'fedora.linux_system_roles' is converted to 'NAMESPACE.COLLECTION'. "
            "If the role contains subroles, the subrole will automatically be "
            "added to the extra mapping list."
        ),
    )
    default_meta_runtime = Path(__file__).parent / "lsr_role2collection" / "runtime.yml"
    parser.add_argument(
        "--meta-runtime",
        type=str,
        default=os.environ.get("COLLECTION_META_RUNTIME", default_meta_runtime),
        help=(
            "This is the path to the collection meta/runtime.yml - the default "
            f"is {default_meta_runtime}."
        ),
    )
    parser.add_argument(
        "--extra-script",
        type=Path,
        default=os.environ.get("COLLECTION_EXTRA_SCRIPT"),
        help=(
            "Executable script to run to do any extra conversions - the default "
            f"is {EXTRA_SCRIPT} in the role root directory."
        ),
    )
    # the default of --duplicate-plugins: the system roles duplicate
    # plugins, and the file names from COLLECTION_DUPLICATE_PLUGINS -
    # a comma delimited list - which adds to them, as the option does:
    # the defaults cannot be opted out of
    default_duplicate_plugins = list(DEFAULT_DUPLICATE_PLUGINS)
    default_duplicate_plugins += [
        name.strip()
        for name in os.environ.get("COLLECTION_DUPLICATE_PLUGINS", "").split(",")
        if name.strip()
    ]
    parser.add_argument(
        "--duplicate-plugins",
        action="append",
        default=default_duplicate_plugins,
        metavar="PLUGIN",
        help=(
            "File name of a plugin, e.g. sr_fingerprint.py, which several "
            "roles of the collection ship, and which is a duplicate that is "
            "expected and ok: the first conversion of the collection copies "
            "it, and the conversions of the other roles skip their copy of "
            "it, instead of reporting a collision; may be specified "
            "multiple times; default to sr_fingerprint.py and "
            "ini_file_python_36.py, and to the file names in the comma "
            "delimited list COLLECTION_DUPLICATE_PLUGINS"
        ),
    )
    args, unknown = parser.parse_known_args()

    role = args.role
    if not role:
        parser.print_help()
        logging.error("Message: role is not specified.")
        os._exit(errno.EINVAL)

    src_meta_runtime = Path(args.meta_runtime)
    if not src_meta_runtime.exists():
        parser.print_help()
        logging.error("There is no source file specified for the meta/runtime.yml")
        os._exit(errno.EINVAL)

    new_role = args.new_role
    if not new_role:
        new_role = role

    namespace = args.namespace
    collection = args.collection
    prefix = namespace + "." + collection + "."
    top_dest_path = args.dest_path.resolve()
    current_dest = os.path.expanduser(str(top_dest_path))
    replace_dot = args.replace_dot
    subrole_prefix = args.subrole_prefix
    readme_path = args.readme
    # the file names of the plugins which several roles of the
    # collection ship as duplicates which are expected and ok - the
    # first conversion of the collection copies such a plugin, and the
    # conversions of the other roles skip their copy of it - see
    # _copy_plugin_file
    duplicate_plugins = frozenset(args.duplicate_plugins or ())

    src_path = args.src_path.resolve()
    src_owner = args.src_owner
    if not src_owner:
        src_owner = os.path.basename(src_path)
    _tasks_main = src_path / "tasks/main.yml"
    if not _tasks_main.exists():
        src_path = src_path / role
        _tasks_main = src_path / "tasks/main.yml"

    if not _tasks_main.exists():
        logging.error(
            f"Neither {src_path} nor {src_path.parent} is a role top directory."
        )
        sys.exit(errno.ENOENT)

    # Assume fedora is the default namespace and linux_system_roles is
    # the default collection.
    #
    # Input: "a-owner.role0:newrole0,\
    #         a-owner.role1:linux_system_roles.role1,\
    #         a-owner.role2:fedora.linux_system_roles.role2,\
    #         my_namespace.my_collection.role3:redhat.rhel_system_roles.role3,\
    #         my_namespace.my_collection.role4:linux_system_roles.role4,\
    #         my_namespace.my_collection.role5:role5,\
    #         my_namespace0.my_collection0:my_namespace1.my_collection1"
    # Output:
    # [
    #   {'src_name': {'src_owner': 'linux-system-roles', 'role': 'role0'},
    #    'dest_name': {'dest_prefix': None, 'role': 'newrole0'}},
    #   {'src_name': {'src_owner': 'a-owner', 'role': 'role1'},
    #    'dest_name': {'dest_prefix': 'fedora.linux_system_roles', 'role': 'role1'},
    #   {'src_name': {'src_owner': 'a-owner', 'role': 'role2'},
    #    'dest_name': {'dest_prefix': 'fedora.linux_system_roles', 'role': 'role2'}}
    # ],
    # [
    #   {'src_name': {'src_coll': 'my_namespace.my_collection.role3'},
    #    'dest_name': {'dest_coll': 'redhat.rhel_system_roles.role3}},
    #   {'src_name': {'src_coll': 'my_namespace.my_collection.role4'},
    #    'dest_name': {'dest_coll': 'fedora.linux_system_roles.role4}},
    #   {'src_name': {'src_coll': 'my_namespace.my_collection.role3'},
    #    'dest_name': {'dest_coll': 'fedora.linux_system_roles.role3'}},
    #   {'src_name': {'src_coll': 'my_namespace0.my_collection0'},
    #    'dest_name': {'dest_coll': 'my_namespace1.my_collection1'}},
    # ]
    # Note: Skip if the role in the given src_name is the role to be converted.
    def parse_extra_mapping(mapping_str, namespace, collection, role):
        _mapping_list = mapping_str.split(",")
        _mapping_role_list = []
        _mapping_coll_list = []
        for _map in _mapping_list:
            _item = _map.split(":")
            if len(_item) == 2:
                # src and dest are identical
                if _item[0] == _item[1]:
                    continue
                _mapping_dict = {}
                _src = _item[0].split(".")
                _src_name = {}
                if len(_src) == 1:
                    # "rolename"
                    if _src[0] == role:
                        continue
                    _src_name["src_owner"] = None
                    _src_name["role"] = _src[0]
                    _mapping_dict["src_name"] = _src_name
                elif len(_src) == 2:
                    # "linux-system-roles.rolename" or "fedora.linux_system_roles"
                    if _src[1] == role:
                        continue
                    elif _src[0] == "fedora" and _src[1] == "linux_system_roles":
                        _src_name["src_coll"] = _item[0]
                    else:
                        _src_name["src_owner"] = _src[0]
                        _src_name["role"] = _src[1]
                    _mapping_dict["src_name"] = _src_name
                elif len(_src) == 3:
                    # FQCN
                    _src_name["src_coll"] = _item[0]
                    _mapping_dict["src_name"] = _src_name

                _dest = _item[1].split(".")
                _dest_name = {}
                if len(_src) == 1 or len(_src) == 2:
                    if len(_dest) == 1:
                        # "rolename"
                        _dest_name["dest_prefix"] = None
                        _dest_name["role"] = _dest[0]
                    elif len(_dest) == 2:
                        # "collection.rolename" or "namespace.collection"
                        if (
                            _src[0] == "fedora" and _src[1] == "linux_system_roles"
                        ) or (_dest[0] == namespace and _dest[1] == collection):
                            _dest_name["dest_coll"] = _item[1]
                        else:
                            _dest_name["dest_prefix"] = "{0}.{1}.".format(
                                namespace, _dest[0]
                            )
                            _dest_name["role"] = _dest[1]
                    elif len(_dest) == 3:
                        # "namespace.collection.rolename"
                        _dest_name["dest_prefix"] = "{0}.{1}.".format(
                            _dest[0], _dest[1]
                        )
                        _dest_name["role"] = _dest[2]
                    _mapping_dict["dest_name"] = _dest_name
                    if (
                        "dest_coll" in _dest_name.keys()
                        and _dest_name["dest_coll"] == _item[1]
                    ):
                        _mapping_coll_list.append(_mapping_dict)
                    else:
                        _mapping_role_list.append(_mapping_dict)
                elif len(_src) == 3:
                    if len(_dest) == 1:
                        # "rolename"
                        _dest_name["dest_coll"] = "{0}.{1}.{2}".format(
                            namespace, collection, _item[1]
                        )
                    elif len(_dest) == 2:
                        # "collection.rolename"
                        _dest_name["dest_coll"] = "{0}.{1}".format(namespace, _item[1])
                    elif len(_dest) == 3:
                        # FQCN
                        _dest_name["dest_coll"] = _item[1]
                    _mapping_dict["dest_name"] = _dest_name
                    _mapping_coll_list.append(_mapping_dict)
                else:
                    print(
                        "ERROR: Ignoring invalid extra-mapping value {0}".format(_map)
                    )
        return _mapping_role_list, _mapping_coll_list

    extra_mapping, extra_coll_mapping = parse_extra_mapping(
        args.extra_mapping, namespace, collection, role
    )
    add_subrole_mappings(
        extra_mapping, src_path, namespace, collection, subrole_prefix, replace_dot
    )

    extra_mapping_src_owner = list(
        map(itemgetter("src_owner"), list(map(itemgetter("src_name"), extra_mapping)))
    )
    extra_mapping_src_role = list(
        map(itemgetter("role"), list(map(itemgetter("src_name"), extra_mapping)))
    )
    extra_mapping_dest_prefix = list(
        map(
            itemgetter("dest_prefix"), list(map(itemgetter("dest_name"), extra_mapping))
        )
    )
    extra_mapping_dest_role = list(
        map(itemgetter("role"), list(map(itemgetter("dest_name"), extra_mapping)))
    )

    dest_path = Path.joinpath(
        top_dest_path, "ansible_collections/" + namespace + "/" + collection
    )
    _tests_dest_path = args.tests_dest_path
    if _tests_dest_path:
        tests_dest_path = Path(_tests_dest_path)
    else:
        tests_dest_path = dest_path
    # whether the tests of the role are copied into the collection
    # tree - the default, tests_dest_path being the directory of the
    # collection - or outside of it, with --tests-dest-path: a
    # playbook inside the collection tree resolves its bare action
    # names against the collection on modern ansible-core, which
    # infers the collection from the location of the playbook, while a
    # playbook outside of it searches ansible.builtin only - see
    # collection_default_search
    tests_in_collection = tests_dest_path.resolve() == dest_path.resolve()

    os.makedirs(dest_path, exist_ok=True)

    roles_dir = dest_path / "roles"
    tests_dir = tests_dest_path / "tests"
    plugin_dir = dest_path / "plugins"
    module_utils_dir = plugin_dir / "module_utils"
    docs_dir = dest_path / "docs"
    meta_dir = dest_path / "meta"

    extra_script = args.extra_script
    if extra_script and not which(extra_script):
        logging.error(f"The extra-script {extra_script} is not an executable.")
        sys.exit(errno.ENOENT)
    elif not extra_script:
        extra_script = src_path / EXTRA_SCRIPT
        if not which(extra_script):
            extra_script = None

    _extras = set(os.listdir(src_path)).difference(ALL_DIRS)
    for dir in EXCLUDE_FROM_COPY:
        try:
            _extras.remove(dir)
        except KeyError:
            pass
    extras = [src_path / e for e in _extras]

    global config
    config = {
        "namespace": namespace,
        "collection": collection,
        "role": new_role,
        "src_path": src_path,
        "dest_path": dest_path,
        "module_utils_dir": module_utils_dir,
    }

    # Copy all plugins and resolve collisions before qualifying any YAML tasks.
    role_names = {src_path: new_role}
    if (src_path / "roles").is_dir():
        for sr in sorted((src_path / "roles").iterdir()):
            dr = sr.name.replace(".", replace_dot)
            if subrole_prefix and not dr.startswith(subrole_prefix):
                dr = subrole_prefix + dr
            role_names[sr] = dr

    collisions = []
    # the ownership of the plugin destinations is shared across the
    # conversions of the release builder - each role of the collection
    # is converted with its own invocation of the converter, so it is
    # persisted in the state file of the collection tree: the
    # destinations owned by the other roles reject a differing output,
    # the roles of this conversion may update their own plugins, and
    # genuinely identical output is shared - see _load_plugin_ownership
    # and _save_plugin_ownership
    try:
        (
            copied_plugins,
            plugin_roles,
            state_sources,
            builtin_usage_state,
            plugin_state,
        ) = _load_plugin_ownership(
            top_dest_path,
            dest_path,
            namespace + "." + collection,
            set(role_names.values()),
        )
    except (OSError, ValueError):
        # already reported by _load_plugin_ownership - the state file
        # is left as it is, and no plugin was copied
        return errno.EIO
    config["plugin_state_sources"] = state_sources
    # the sources of the plugin destinations of this conversion,
    # recorded by their copy - see _record_plugin_source
    config["plugin_sources"] = {}
    flat_utility_owners = {}
    # Both checks below validate the plugins the roles ship - from the
    # source trees and the ownership state - without reading the
    # collection: they run BEFORE the plugins are copied, so a
    # conversion which they reject leaves no plugin files behind in
    # the shared collection - files which the later conversions would
    # otherwise see as leftovers, not being recorded in the ownership
    # state of the failed conversion, and overwrite silently
    # a module of one role and an action plugin of another role with
    # the same callable name are copied to different plugin directories
    # of the collection, so the per-destination copy check cannot see
    # them - check the callable names of all the roles of the
    # conversion against each other - see _check_callable_name_pairs
    role_plugin_names = {
        name: get_role_plugin_names(path) for path, name in role_names.items()
    }
    _check_callable_name_pairs(role_plugin_names, collisions)
    # a plugin of this conversion with the name of a builtin plugin
    # takes over the resolution of the bare builtin name in the tasks
    # of the roles which were converted before it - the release builder
    # converts each role with its own invocation, so the bare names
    # which those conversions left in their tasks are loaded from the
    # plugin ownership state - see _load_plugin_ownership - and the
    # plugin is rejected: the tasks of the roles converted after it are
    # qualified with ansible.builtin instead - see
    # _builtin_task_conflicts
    _check_builtin_plugin_names(role_plugin_names, builtin_usage_state, collisions)
    if collisions:
        return 1
    converted_plugins = {
        path: convert_role_plugins(
            path,
            dest_path,
            name,
            copied_plugins,
            collisions=collisions,
            role_names=role_names,
            flat_utility_owners=flat_utility_owners,
            duplicate_plugins=duplicate_plugins,
        )
        for path, name in role_names.items()
    }
    config["module_utils"] = gather_module_utils_parts(
        module_utils_dir, flat_utility_owners
    )
    # A link into the module_utils of another role of the conversion is
    # an entry point for the source of that role, so it is rewritten in
    # the pass of the role which owns the target - the utilities are
    # relocated to the module_utils of the collection, which the
    # plugins of all of the roles import from.  A link into the other
    # plugin directories of another role - its library,
    # action_plugins, ... - never gets here: the copy of the plugins
    # rejects it - see _copy_plugin_file.
    paths_by_name = {name: path for path, name in role_names.items()}
    for path, files in list(converted_plugins.items()):
        own_files = set(files)
        for link in files[:]:
            if not link.is_symlink():
                continue
            target = _realpath_in_collection(link)
            if target is None or module_utils_dir not in target.parents:
                continue
            target_role = paths_by_name.get(copied_plugins.get(target))
            if (
                target_role is not None
                and target_role != path
                and target not in own_files
            ):
                files.remove(link)
                converted_plugins[target_role].append(link)
    shared_plugin_content = {}
    # plugin_roles is the map loaded from the plugin ownership state -
    # the destinations owned by the roles of the other conversions of
    # the collection - extended with the plugins of this conversion -
    # see _load_plugin_ownership
    for path, name in role_names.items():
        rewrite_plugin_imports(
            converted_plugins[path],
            path,
            name,
            shared_plugin_content,
            plugin_roles,
            collisions=collisions,
        )
    if collisions:
        return 1

    relocated_modules = set().union(*(get_role_modules(path) for path in role_names))
    role_modules = get_fqcn_role_modules(src_path)
    # the plugins shipped by the other conversions of the collection -
    # loaded from the plugin ownership state, see
    # _load_plugin_ownership - are a part of the assembled collection
    # just as the plugins relocated from the sub-roles of this
    # conversion are: a plugin of another role with the name of a
    # builtin takes over the collection-relative resolution of the bare
    # name in the tasks of the roles of this conversion, so their bare
    # builtin names are qualified with ansible.builtin - see
    # _builtin_task_conflicts - regardless of the order in which the
    # release builder converts the roles of the collection
    collection_modules = _collection_plugin_names(copied_plugins, dest_path)
    builtin_conflicts = _builtin_task_conflicts(
        (relocated_modules | collection_modules) - role_modules
    )
    # the builtin names which the tasks of this conversion call with
    # their bare name and leave unqualified - recorded by the file
    # transformer, and persisted with the plugin ownership state, so
    # that a later conversion of another role of the collection which
    # ships a plugin with one of these names is rejected - see
    # _check_builtin_plugin_names
    builtin_usage = set()
    transformer_args = {
        "namespace": namespace,
        "collection": collection,
        "prefix": prefix,
        "subrole_prefix": subrole_prefix,
        "replace_dot": replace_dot,
        # get role modules - will need to find and convert these to use FQCN
        "role_modules": role_modules,
        "builtin_conflicts": builtin_conflicts,
        "builtin_usage": builtin_usage,
        # the collections keyword of the meta/main.yml of the role - the
        # search list of the tasks of the role, checked before
        # ansible.builtin when a task has no explicit collections
        # keyword - see _qualified_action_name
        "role_meta_collections": _role_meta_collections(src_path),
        # the extra collection mappings, as a dict - the collections
        # which the converted files reference are renamed by the
        # mappings after the transformation - see file_replace - so the
        # action analysis of the tasks uses the mapped collections -
        # see _mapped_collections_list
        "extra_coll_mapping": {
            _emap["src_name"]["src_coll"]: _emap["dest_name"]["dest_coll"]
            for _emap in extra_coll_mapping
        },
        "src_owner": src_owner,
        "top_dir": current_dest,
        "extra_mapping_src_owner": extra_mapping_src_owner,
        "extra_mapping_src_role": extra_mapping_src_role,
        "extra_mapping_dest_prefix": extra_mapping_dest_prefix,
        "extra_mapping_dest_role": extra_mapping_dest_role,
    }

    # Role - copy subdirectories, tasks, defaults, vars, etc., in the system role to
    # DEST_PATH/ansible_collections/NAMESPACE/COLLECTION/roles/ROLE.
    copy_tree_with_replace(
        src_path, dest_path, role, new_role, ROLE_DIRS, transformer_args
    )

    # ==============================================================================

    copy_tree_with_replace(
        src_path,
        tests_dest_path,
        role,
        new_role,
        TESTS,
        transformer_args,
        isrole=False,
        in_collection=tests_in_collection,
        ignoreme=[
            "artifacts",
            "linux-system-roles.*",
            "__pycache__",
            ".git*",
            "ansible-sshd",
        ],
    )

    convert_tests_plugin_symlinks(
        tests_dir / new_role, new_role, dest_path, src_path, role_names
    )
    # remove symlinks in the tests/role.
    removeme = ["library", "modules", "module_utils", "roles"]
    cleanup_symlinks(tests_dir / new_role, role, removeme)

    # ==============================================================================

    def update_readme(src_path, filename, rolename, comment, issubrole=False):
        if not filename.startswith("README"):
            return
        if filename == "README.md":
            title = rolename
        else:
            m = re.match(r"README(.*)(\.md)", filename)
            title = rolename + m.group(1)
        main_doc = dest_path / "README.md"
        if not main_doc.exists():
            if readme_path and Path(readme_path).exists():
                with open(readme_path, encoding="utf-8") as f:
                    _s = f.read()
            else:
                _s = textwrap.dedent("""\
                    # {0} {1} collections
                    """).format(namespace, collection)

            s = textwrap.dedent("""\
                {0}

                {1}

                <!--ts-->
                  * {2}
                <!--te-->
                """).format(_s, comment, title)
            with open(main_doc, "w", encoding="utf-8") as f:
                f.write(s)
        else:
            with open(main_doc, encoding="utf-8") as f:
                s = f.read()
            role_link = "{0}".format(title)
            if role_link not in s:
                if comment not in s:
                    text = s + textwrap.dedent("""\

                        {2}

                        <!--ts-->
                          * {3}
                        <!--te-->
                        """).format(namespace, collection, comment, role_link)
                else:
                    find = r"({0}\n\n<!--ts-->\n)(( |\*|\w|\[|\]|\(|\)|\.|/|-|\n|\r)+)".format(
                        comment
                    )
                    replace = r"\1\2  * {0}\n".format(role_link)
                    text = re.sub(find, replace, s, flags=re.M)
                with open(main_doc, "w", encoding="utf-8") as f:
                    f.write(text)

    # Copy docs, design_docs, and examples to
    # DEST_PATH/ansible_collections/NAMESPACE/COLLECTION/docs/ROLE.
    # Copy README.md to DEST_PATH/ansible_collections/NAMESPACE/COLLECTION/roles/ROLE.
    # Generate a top level README.md which contains links to roles/ROLE/README.md.
    def process_readme(
        src_path, filename, role, new_role, original=None, issubrole=False
    ):
        """
        Copy src_path/filename to dest_path/docs/new_role.
        filename could be README.md, README-something.md, or something.md.
        Create a primary README.md in dest_path, which points to dest_path/docs/new_role/filename
        with the title new_role or new_role-something.
        """
        src = src_path / filename
        dest = roles_dir / new_role / filename
        # copy
        logging.info(f"Copying doc {filename} to {dest}")
        copy2(src, dest, follow_symlinks=False)
        dest = roles_dir / new_role
        file_patterns = ["*.md", "*.html"]
        file_replace(dest, src_owner + "." + role, prefix + new_role, file_patterns)
        # --extra-mapping SRCROLENAME:DESTROLENAME(or FQCN)
        for _emap in extra_mapping:
            # Replacing SRC_OWNER.ROLE with FQCN
            _from = "{0}.{1}".format(
                (
                    _emap["src_name"]["src_owner"]
                    if _emap["src_name"]["src_owner"]
                    else src_owner
                ),
                _emap["src_name"]["role"],
            )
            _to = "{0}{1}".format(
                (
                    _emap["dest_name"]["dest_prefix"]
                    if _emap["dest_name"]["dest_prefix"]
                    else prefix
                ),
                _emap["dest_name"]["role"],
            )
            file_replace(dest, _from, _to, file_patterns)
            # Replacing unprefixed ROLE with FQCN
            _from = " {0}".format(_emap["src_name"]["role"])
            _to = " {0}{1}".format(
                (
                    _emap["dest_name"]["dest_prefix"]
                    if _emap["dest_name"]["dest_prefix"]
                    else prefix
                ),
                _emap["dest_name"]["role"],
            )
            file_replace(dest, _from, _to, file_patterns)
        if original:
            file_replace(dest, original, prefix + new_role, file_patterns)
        if filename == "README.md":
            if issubrole:
                comment = "### Private Roles"
            else:
                comment = "### Supported Roles"
            update_readme(src_path, filename, new_role, comment, issubrole)

    ignoreme = ["linux-system-roles.*"]
    dest = docs_dir / new_role
    # the playbooks of the docs - the examples - are copied into the
    # collection tree, like the tests: they resolve their bare names
    # against the collection on modern ansible-core - see
    # collection_default_search - and the collections keyword of the
    # meta/main.yml of the role does not apply to them - see
    # role_meta_collections
    docs_transformer_args = dict(transformer_args)
    docs_transformer_args["collection_default_search"] = True
    docs_transformer_args["role_meta_collections"] = None
    for doc in DOCS:
        src = src_path / doc
        if src.is_dir():
            logging.info(f"Copying docs {src} to {dest}")
            lsr_copytree(
                src,
                dest,
                symlinks=False,
                ignore=ignore_patterns(*ignoreme),
                dirs_exist_ok=True,
            )
            if doc == "examples":
                lsrxfrm = LSRTransformer(
                    dest,
                    docs_transformer_args,
                    False,
                    role,
                    new_role,
                    LSRFileTransformer,
                )
                lsrxfrm.run()
        elif src.is_file():
            process_readme(src_path, doc, role, new_role)

    # Remove symlinks in the docs/role (e.g., in the examples).
    removeme = ["library", "modules", "module_utils", "roles"]
    cleanup_symlinks(dest, new_role, removeme)

    # ==============================================================================

    # Extra files and directories including the sub-roles
    for extra in extras:
        if extra.name in TOX:
            continue
        if extra.name.endswith(".md"):
            # E.g., contributing.md, README-devel.md and README-testing.md
            process_readme(extra.parent, extra.name, role, new_role)
        elif extra.is_dir():
            # Copying sub-roles to the roles dir and its tests and README are also
            # handled in the same way as the parent role's are.
            if extra.name == "roles":
                for sr, dr in role_names.items():
                    if sr == src_path:
                        continue
                    # The tasks of the sub-role are qualified against the
                    # modules of the sub-role and those of the main role -
                    # not those of the other sub-roles, which may never
                    # load - see get_fqcn_role_modules
                    subrole_transformer_args = dict(transformer_args)
                    subrole_transformer_args["role_modules"] = get_fqcn_role_modules(
                        src_path, sr
                    )
                    subrole_transformer_args["builtin_conflicts"] = (
                        builtin_conflicts - subrole_transformer_args["role_modules"]
                    )
                    # the meta collections of the sub-role - the search
                    # list of the tasks of the sub-role - see
                    # _qualified_action_name
                    subrole_transformer_args["role_meta_collections"] = (
                        _role_meta_collections(sr)
                    )
                    copy_tree_with_replace(
                        sr, dest_path, dr, dr, ROLE_DIRS, subrole_transformer_args
                    )
                    # copy tests dir to dest_path/"tests"
                    copy_tree_with_replace(
                        sr,
                        tests_dest_path,
                        dr,
                        dr,
                        TESTS,
                        subrole_transformer_args,
                        isrole=False,
                        in_collection=tests_in_collection,
                        ignoreme=[
                            "artifacts",
                            "linux-system-roles.*",
                            "__pycache__",
                            ".git*",
                        ],
                    )
                    # Convert symlinks in tests plugin directories to point to collection plugins.
                    convert_tests_plugin_symlinks(
                        tests_dir / dr, dr, dest_path, sr, role_names
                    )
                    # remove symlinks in the tests/new_role.
                    removeme = ["library", "modules", "module_utils", "roles"]
                    cleanup_symlinks(tests_dir / dr, dr, removeme)
                    # copy README.md to dest_path/roles/sr.name
                    _readme = sr / "README.md"
                    if _readme.is_file():
                        process_readme(
                            sr, "README.md", dr, dr, original=sr.name, issubrole=True
                        )
                    if sr.name != dr:
                        # replace "sr.name" with "dr" in role_dir
                        dirs = ["roles", "docs", "tests"]
                        for dir in dirs:
                            role_dir = dest_path / dir
                            file_patterns = ["*.yml", "*.md"]
                            file_replace(
                                role_dir,
                                re.escape("\b" + sr.name + "\b"),
                                dr,
                                file_patterns,
                            )
            elif extra.name == ".ostree":
                # copy to role directory within collection
                dest = dest_path / "roles" / new_role / extra.name
                logging.info(f"Copying extra {extra} to {dest}")
                lsr_copytree(extra, dest)
            # Other extra directories are copied to the collection dir as they are.
            else:
                dest = dest_path / extra.name
                logging.info(f"Copying extra {extra} to {dest}")
                lsr_copytree(extra, dest)
        # Other extra files.
        else:
            do_copy = True
            if extra.name.endswith(".yml") and "playbook" in extra.name:
                # some-playbook.yml is copied to docs/role dir.
                dest = dest_path / "docs" / new_role
                dest.mkdir(parents=True, exist_ok=True)
            elif extra.name == ".ansible-lint":
                # process .ansible-lint
                dest = dest_path / "roles" / new_role / ".ansible-lint"
                process_ansible_lint(extra, dest, new_role)
                do_copy = False
            else:
                # If the extra file 'filename' has no extension, it is copied to the collection dir as
                # 'filename-ROLE'. If the extra file is 'filename.ext', it is copied to 'filename-ROLE.ext'.
                dest = dest_path / add_rolename(extra.name, new_role)
            if do_copy:
                logging.info(f"Copying extra {extra} to {dest}")
                copy2(extra, dest, follow_symlinks=False)

    dest = dest_path / "docs" / new_role
    if dest.is_dir():
        lsrxfrm = LSRTransformer(
            dest, docs_transformer_args, False, role, new_role, LSRFileTransformer
        )
        lsrxfrm.run()

    if not meta_dir.exists():
        meta_dir.mkdir()
    copyfile(src_meta_runtime, meta_dir / "runtime.yml")

    if extra_script:
        env = {}
        env.update(os.environ)
        env.update(
            {
                "LSR_ROLES_DIR": roles_dir / role,
                "LSR_TESTS_DIR": tests_dir / role,
                "LSR_NAMESPACE": namespace,
                "LSR_COLLECTION": collection,
                "LSR_ROLE": role,
                "LSR_NEW_ROLE": new_role,
            }
        )
        subprocess.check_call(
            [str(extra_script.resolve())],
            cwd=roles_dir / role,
            env=env,
        )

    # Handle --extra-mapping FQCN0:FQCN1 or FQCN2:ROLE3
    file_patterns = ["*.yml", "*.md"]
    for _emap in extra_coll_mapping:
        # Replacing SRC_OWNER.ROLE with FQCN
        _from = "{0}".format(_emap["src_name"]["src_coll"])
        _to = "{0}".format(_emap["dest_name"]["dest_coll"])
        # role
        file_replace(roles_dir / new_role, _from, _to, file_patterns)
        # subroles
        for sr in roles_dir.iterdir():
            if sr.name.startswith(subrole_prefix):
                file_replace(roles_dir / sr.name, _from, _to, file_patterns)
        # tests
        file_replace(tests_dir / new_role, _from, _to, file_patterns)
        # docs
        file_replace(docs_dir / new_role, _from, _to, file_patterns)
        # meta
        file_replace(meta_dir, _from, _to, file_patterns)

    # Copy processed README.md to the docs dir after renaming it to README_ROLENAME.md
    role_readmes = [
        roles_dir / new_role / "README.md",
        roles_dir / new_role / "README.html",
    ]
    for readme in role_readmes:
        if readme.is_file():
            if not docs_dir.is_dir():
                if docs_dir.exists():
                    docs_dir.unlink()
                docs_dir.mkdir()
            docs_readme = docs_dir / "README_{0}{1}".format(
                new_role, os.path.splitext(readme)[1]
            )
            copyfile(readme, docs_readme)

    # Copy CHANGELOG.md to the docs dir after renaming it to CHANGELOG_ROLENAME.md
    changelog_md = src_path / "CHANGELOG.md"
    if changelog_md.is_file():
        if not docs_dir.is_dir():
            if docs_dir.exists():
                docs_dir.unlink()
            docs_dir.mkdir()
        role_changelog_md = docs_dir / "CHANGELOG_{0}.md".format(new_role)
        copyfile(changelog_md, role_changelog_md)

    default_collections_paths = "~/.ansible/collections:/usr/share/ansible/collections"
    default_collections_paths_list = list(
        map(os.path.expanduser, default_collections_paths.split(":"))
    )
    # top_dest_path is not in the default collections path.
    # suggest to run ansible-playbook with ANSIBLE_COLLECTIONS_PATH env var.
    if current_dest not in default_collections_paths_list:
        ansible_collections_paths = current_dest + ":" + default_collections_paths
        logging.debug(
            f"Run ansible-playbook with environment variable ANSIBLE_COLLECTIONS_PATH={ansible_collections_paths}"
        )
    # persist the ownership of the plugin destinations, including the
    # plugins of the roles of this conversion, for the conversions of
    # the other roles of the collection - see _save_plugin_ownership;
    # the state is committed only after the collection changes of this
    # conversion succeeded, and a failure to save it fails the
    # conversion - the state coordinates the conversions of the roles
    # of the collection, and a conversion whose state was not saved
    # would let the later conversions overwrite its plugins
    try:
        _save_plugin_ownership(
            top_dest_path,
            dest_path,
            namespace + "." + collection,
            copied_plugins,
            builtin_usage,
            set(role_names.values()),
            plugin_state,
        )
    except OSError:
        # already reported by _save_plugin_ownership - the last usable
        # state file is preserved
        return errno.EIO
    return 0


if __name__ == "__main__":
    sys.exit(role2collection())
