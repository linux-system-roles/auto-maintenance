# SPDX-License-Identifier: GPL-2.0-or-later
"""unit tests for lsr_role2collection"""

import errno
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from io import StringIO
from pathlib import Path
from unittest.mock import patch
import unittest

import yaml

from lsr_role2collection import (
    add_subrole_mappings,
    convert_role_plugins,
    convert_tests_plugin_symlinks,
    file_replace,
    copy_tree_with_replace,
    get_fqcn_role_modules,
    import_replace,
    from_replace,
    _rewrite_root_from_imports,
    _write_plugin_bytes,
    gather_module_utils_parts,
    add_rolename,
    config,
    rewrite_plugin_imports,
    _save_plugin_ownership,
    IMPORT_RE,
    FROM_RE,
    LSRFileTransformer,
    LSRFileTransformerBase,
)

src_path = os.environ.get("COLLECTION_SRC_PATH", "/var/tmp/linux-system-roles")
dest_path = os.environ.get("COLLECTION_DEST_PATH", "/var/tmp/collections")
namespace = os.environ.get("COLLECTION_NAMESPACE", "fedora")
collection_name = os.environ.get("COLLECTION_NAME", "system_roles")
rolename = "systemrole"
newrolename = "newsystemrole"
otherroles = ["other0", "other1", "other2"]
newotherroles = ["newother0", "newother1", "newother2"]
prefix = namespace + "." + collection_name
prefixdot = prefix + "."
otherprefix = "mynamespace.mycollection"
otherprefixdot = "mynamespace.mycollection."

test_yaml_str = textwrap.dedent("""\
    # SPDX-License-Identifier: MIT
    ---
    - name: Ensure that the role runs with default parameters
      hosts: all
      {0}:
        - {1}
            {2} {3}{4}{5}
    """)


def run_plugin(plugin, collection_search_path):
    """Run a converted plugin with the collection on the import path and asserts enabled."""
    env = dict(os.environ, PYTHONPATH=str(collection_search_path))
    env.pop("PYTHONOPTIMIZE", None)
    return subprocess.run(
        [sys.executable, str(plugin)], capture_output=True, text=True, env=env
    )


class LSRRole2Collection(unittest.TestCase):
    """test lsr_role2collection"""

    def test_add_subrole_mappings(self):
        """Map subroles to the same names used when copying them."""
        with tempfile.TemporaryDirectory() as tmpdir:
            role_path = Path(tmpdir) / "metrics"
            subroles_path = role_path / "roles"
            for name in ("pcp", "keyserver", "foo.bar"):
                (subroles_path / name).mkdir(parents=True)
            (subroles_path / "README.md").touch()
            mappings = [
                {
                    "src_name": {"src_owner": None, "role": "keyserver"},
                    "dest_name": {"dest_prefix": None, "role": "custom_keyserver"},
                }
            ]

            add_subrole_mappings(
                mappings,
                role_path,
                "fedora",
                "linux_system_roles",
                "private_metrics_subrole_",
                "_",
            )

            self.assertEqual(
                mappings,
                [
                    {
                        "src_name": {"src_owner": None, "role": "keyserver"},
                        "dest_name": {"dest_prefix": None, "role": "custom_keyserver"},
                    },
                    {
                        "src_name": {"src_owner": None, "role": "foo.bar"},
                        "dest_name": {
                            "dest_prefix": "fedora.linux_system_roles.",
                            "role": "private_metrics_subrole_foo_bar",
                        },
                    },
                    {
                        "src_name": {"src_owner": None, "role": "pcp"},
                        "dest_name": {
                            "dest_prefix": "fedora.linux_system_roles.",
                            "role": "private_metrics_subrole_pcp",
                        },
                    },
                ],
            )

    def test_get_fqcn_role_modules(self):
        """Get the modules eligible for the FQCN qualification of the
        task action keys: for the main role, its own modules only - an
        optional sub-role may never load, so a bare action name in the
        tasks of the main role, which may resolve to an Ansible builtin
        there, must not be qualified to the plugin of a sub-role; for a
        sub-role, its own modules and those of the main role - both are
        on its module path, since a sub-role runs only from within the
        main role. The inventory includes the modules whose names are
        Ansible task keywords (e.g. name) or legacy with_* loop
        keywords - such a module is excluded only when the direct task
        keys are checked, in task_cb, while its module reference in the
        value of `action` or `local_action` remains eligible. The
        standalone action plugins of action_plugins/ - with no matching
        library module - are included as well."""
        with tempfile.TemporaryDirectory() as tmpdir:
            role_path = Path(tmpdir) / "metrics"
            library_path = role_path / "library"
            library_path.mkdir(parents=True)
            (library_path / "mymod.py").touch()
            action_plugins_path = role_path / "action_plugins"
            action_plugins_path.mkdir()
            (action_plugins_path / "act_only.py").touch()
            (action_plugins_path / "__init__.py").touch()
            subrole_path = role_path / "roles" / "pcp"
            subrole_library = subrole_path / "library"
            subrole_library.mkdir(parents=True)
            for mod in ("name", "when", "with_items", "pcp_push"):
                (subrole_library / (mod + ".py")).touch()
            subrole_action_plugins = subrole_path / "action_plugins"
            subrole_action_plugins.mkdir()
            (subrole_action_plugins / "sub_act.py").touch()
            # a task keyword name - included, like a library module named
            # after a task keyword
            (subrole_action_plugins / "vars.py").touch()
            # a non-Python entry of action_plugins/ - not a standalone
            # action plugin
            (subrole_action_plugins / "data.json").touch()
            # another sub-role - its modules are in the inventory of
            # neither the main role nor the pcp sub-role
            other_library = role_path / "roles" / "other" / "library"
            other_library.mkdir(parents=True)
            (other_library / "other_mod.py").touch()

            # the main role: its own modules only, not those of its
            # sub-roles
            self.assertEqual(
                get_fqcn_role_modules(role_path),
                {"mymod", "act_only"},
            )
            # the sub-role: its own modules and those of the main role
            self.assertEqual(
                get_fqcn_role_modules(role_path, subrole_path),
                {
                    "mymod",
                    "pcp_push",
                    "act_only",
                    "sub_act",
                    "name",
                    "when",
                    "with_items",
                    "vars",
                },
            )

    def test_task_cb_subrole_module_policy(self):
        """A bare action name is qualified only against the modules which
        are guaranteed to be the source of the name at the runtime of
        the legacy role: the tasks of the main role are qualified
        against the modules of the main role only - an optional
        sub-role may never load, and the bare name may resolve to an
        Ansible builtin there - while the tasks of a sub-role, which
        runs only from within the main role, are qualified against the
        modules of the sub-role and those of the main role."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "metrics"
            main_library = role_path / "library"
            main_library.mkdir(parents=True)
            (main_library / "mymod.py").touch()
            subrole_path = role_path / "roles" / "pcp"
            subrole_library = subrole_path / "library"
            subrole_library.mkdir(parents=True)
            (subrole_library / "pcp_push.py").touch()

            main_tasks_path = top / "tasks_main.yml"
            main_tasks_path.write_text(
                "- name: run the module of the role\n"
                "  mymod:\n"
                "    arg: value\n"
                "- name: use the module of the sub-role by its bare name\n"
                "  pcp_push:\n"
                "    arg: value\n"
            )
            sub_tasks_path = top / "tasks_sub.yml"
            sub_tasks_path.write_text(
                "- name: run the module of the sub-role\n"
                "  pcp_push:\n"
                "    arg: value\n"
                "- name: use the module of the main role by its bare name\n"
                "  mymod:\n"
                "    arg: value\n"
            )
            # the tasks of the main role are qualified against its own
            # modules; the tasks of the sub-role against its own modules
            # and those of the main role - see get_fqcn_role_modules
            for tasks_path, role_modules, subrole in (
                (main_tasks_path, get_fqcn_role_modules(role_path), "metrics"),
                (sub_tasks_path, get_fqcn_role_modules(role_path, subrole_path), "pcp"),
            ):
                transformer_args = {
                    "namespace": namespace,
                    "collection": collection_name,
                    "prefix": prefixdot,
                    "subrole_prefix": "",
                    "replace_dot": "_",
                    "role_modules": role_modules,
                    "src_owner": "linux-system-roles",
                    "top_dir": dest_path,
                    "extra_mapping_src_owner": [],
                    "extra_mapping_src_role": [],
                    "extra_mapping_dest_prefix": [],
                    "extra_mapping_dest_role": [],
                }
                lsrft = LSRFileTransformer(
                    str(tasks_path), subrole, subrole, transformer_args
                )
                lsrft.run()
                lsrft.outputfile = str(tasks_path)
                lsrft.write()

            # the tasks of the main role: its own module is qualified;
            # the sub-role's non-builtin name remains bare
            self.assertEqual(
                main_tasks_path.read_text(),
                "- name: run the module of the role\n"
                "  " + prefixdot + "mymod:\n"
                "    arg: value\n"
                "- name: use the module of the sub-role by its bare name\n"
                "  pcp_push:\n"
                "    arg: value\n",
            )
            # the tasks of the sub-role: both its own module and that of
            # the main role are qualified
            self.assertEqual(
                sub_tasks_path.read_text(),
                "- name: run the module of the sub-role\n"
                "  " + prefixdot + "pcp_push:\n"
                "    arg: value\n"
                "- name: use the module of the main role by its bare name\n"
                "  " + prefixdot + "mymod:\n"
                "    arg: value\n",
            )

    def test_converted_roles_run_builtin_and_subrole_action(self):
        """A relocated action must not take over a main role's builtin call."""
        playbook_runner = Path(sys.executable).with_name("ansible-playbook")
        if not playbook_runner.exists():
            self.skipTest("ansible-playbook is not installed")
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main = top / "metrics"
            subrole = main / "roles" / "pcp"
            for role in (main, subrole):
                (role / "tasks").mkdir(parents=True)
            (main / "tasks" / "main.yml").write_text(
                "- debug: {msg: builtin marker}\n"
                "  register: builtin_result\n"
                "- action: debug msg='explicit builtin marker'\n"
                "- include_role: {name: pcp}\n"
            )
            (subrole / "tasks" / "main.yml").write_text("- debug: {}\n")
            (subrole / "action_plugins").mkdir()
            (subrole / "action_plugins" / "debug.py").write_text(
                "from ansible.plugins.action import ActionBase\n"
                "class ActionModule(ActionBase):\n"
                "    def run(self, tmp=None, task_vars=None):\n"
                "        return {'changed': False, 'msg': 'subrole marker'}\n"
            )
            collections = self.convert_plugin_test_role(top, main)
            dest = collections / "ansible_collections" / namespace / collection_name
            tasks = (dest / "roles" / "metrics" / "tasks" / "main.yml").read_text()
            self.assertIn("ansible.builtin.debug:", tasks)
            self.assertIn("action: ansible.builtin.debug", tasks)
            sub_tasks = (dest / "roles" / "pcp" / "tasks" / "main.yml").read_text()
            self.assertIn(prefixdot + "debug:", sub_tasks)

            playbook = top / "play.yml"
            playbook.write_text(
                "- hosts: localhost\n"
                "  gather_facts: false\n"
                f"  roles: [{prefixdot}metrics]\n"
            )
            result = subprocess.run(
                [
                    str(playbook_runner),
                    "-v",
                    "-i",
                    "localhost,",
                    "-c",
                    "local",
                    str(playbook),
                ],
                cwd=top,
                capture_output=True,
                text=True,
                env=dict(os.environ, ANSIBLE_COLLECTIONS_PATH=str(collections)),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for message in (
                "builtin marker",
                "explicit builtin marker",
                "subrole marker",
            ):
                self.assertRegex(result.stdout, rf'"msg":\s*"{message}"')

    def test_builtin_conflict_task_collections(self):
        """A builtin conflict is qualified with ansible.builtin for the
        default collection search of the task only: a task with an
        explicit collections keyword searches those collections - not
        the collection of its role - so its bare name is left unchanged,
        and a task which searches the collection first - a list whose
        first entry is the collection - resolves to the plugin of the
        collection."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main = top / "metrics"
            subrole = main / "roles" / "pcp"
            for role in (main, subrole):
                (role / "tasks").mkdir(parents=True)
            (subrole / "action_plugins").mkdir()
            (subrole / "action_plugins" / "debug.py").write_text(
                "from ansible.plugins.action import ActionBase\n"
                "class ActionModule(ActionBase):\n"
                "    def run(self, tmp=None, task_vars=None):\n"
                "        return {'changed': False, 'msg': 'subrole marker'}\n"
            )
            (main / "tasks" / "main.yml").write_text(
                "- name: default search\n"
                "  debug:\n"
                "    msg: hi\n"
                "- name: external collections\n"
                "  collections: [community.general]\n"
                "  debug:\n"
                "    msg: hi\n"
                "- name: own collection\n"
                f"  collections: [{prefix}]\n"
                "  debug:\n"
                "    msg: hi\n"
                "- name: block collections\n"
                "  block:\n"
                "    - debug:\n"
                "        msg: hi\n"
                "  collections: [community.general]\n"
                "- name: builtin before own\n"
                f"  collections: [ansible.builtin, {prefix}]\n"
                "  debug:\n"
                "    msg: hi\n"
                "- name: other before own\n"
                f"  collections: [community.general, {prefix}]\n"
                "  debug:\n"
                "    msg: hi\n"
            )
            collections = self.convert_plugin_test_role(top, main)
            dest = collections / "ansible_collections" / namespace / collection_name
            tasks = (dest / "roles" / "metrics" / "tasks" / "main.yml").read_text()
            # the default search of a task of a collection-hosted role
            # resolves the bare name against the collection of the role
            # first, so the builtin name is qualified there
            self.assertIn("ansible.builtin.debug:", tasks)
            # the explicit collections of the task take over the search:
            # the collection of the role is not searched, so the bare
            # name resolves as it did in the legacy role, and it stays
            # bare - also when the keyword is on the enclosing block.
            # The tasks are checked structurally, by their exact keys,
            # instead of by a substring of the file: the task of the
            # block keeps exactly the keys it was written with - the
            # collections keyword of the block is not copied into it,
            # and its bare action key is not qualified
            items = yaml.safe_load(tasks)
            external = next(
                item for item in items if item.get("name") == "external collections"
            )
            self.assertEqual(list(external), ["name", "collections", "debug"])
            self.assertEqual(external["debug"], {"msg": "hi"})
            block_item = next(
                item for item in items if item.get("name") == "block collections"
            )
            child = block_item["block"][0]
            self.assertEqual(list(child), ["debug"])
            self.assertEqual(child["debug"], {"msg": "hi"})
            # the collection itself is in the list: its plugin resolves
            # the name first, and the name is qualified with its prefix
            own = tasks.split("own collection")[1].split("block collections")[0]
            self.assertIn(prefixdot + "debug:", own)
            # the list is the search order of the task: when another
            # collection, or ansible.builtin, precedes the collection,
            # the bare name resolves as it did in the legacy role, and
            # it is left bare - only a list which searches the
            # collection first qualifies the name with its prefix
            for item_name in ("builtin before own", "other before own"):
                item = next(i for i in items if i.get("name") == item_name)
                self.assertEqual(list(item), ["name", "collections", "debug"])
                self.assertEqual(item["debug"], {"msg": "hi"})

    def test_role_meta_collections(self):
        """The collections keyword of the meta/main.yml of a role is the
        search list of the tasks of the role, which Ansible checks
        before ansible.builtin: a task without an explicit collections
        keyword resolves its bare builtin-conflicting name against it.
        A meta list which searches the collection first qualifies the
        name with the collection prefix; a meta list which searches
        another collection before the collection leaves the name bare;
        a meta list without the collection, and no meta list at all,
        fall back to the ansible.builtin qualification.  An explicit
        collections keyword of the task keeps its priority over the
        meta list, and the tasks of a playbook - of the tests - are not
        affected by the role meta."""
        for case, meta, task_extra, expected in (
            (
                "meta collection first",
                f"collections: [{prefix}]\n",
                None,
                prefixdot + "debug",
            ),
            (
                "meta other first",
                f"collections: [community.general, {prefix}]\n",
                None,
                "debug",
            ),
            (
                "meta without collection",
                "collections: [community.general]\n",
                None,
                "ansible.builtin.debug",
            ),
            ("no meta collections", None, None, "ansible.builtin.debug"),
            (
                "task keyword overrides meta",
                "collections: [community.general]\n",
                f"  collections: [{prefix}]\n",
                prefixdot + "debug",
            ),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                main = top / "metrics"
                subrole = main / "roles" / "pcp"
                for role in (main, subrole):
                    (role / "tasks").mkdir(parents=True)
                (subrole / "action_plugins").mkdir()
                # the sub-role ships a plugin with the name of the
                # builtin: the bare name of the tasks of the main role
                # is a builtin conflict - see builtin_conflicts
                (subrole / "action_plugins" / "debug.py").write_text(
                    "from ansible.plugins.action import ActionBase\n"
                )
                if meta is not None:
                    (main / "meta").mkdir()
                    (main / "meta" / "main.yml").write_text(
                        "---\n" + meta + "dependencies: []\n"
                    )
                task_text = "- name: t\n"
                if task_extra is not None:
                    task_text += task_extra
                task_text += "  debug:\n    msg: hi\n"
                (main / "tasks" / "main.yml").write_text(task_text)
                (subrole / "tasks" / "main.yml").write_text("- debug: {msg: hi}\n")
                collections = self.convert_plugin_test_role(top, main)
                dest = collections / "ansible_collections" / namespace / collection_name
                tasks = (dest / "roles" / "metrics" / "tasks" / "main.yml").read_text()
                # the action key of the task is exactly the expected
                # name - structural, not a substring of the file
                item = yaml.safe_load(tasks)[0]
                keys = [key for key in item if key not in ("name", "collections")]
                self.assertEqual(keys, [expected])
                self.assertEqual(item[expected], {"msg": "hi"})
        # the tasks of a playbook - of the tests - search ansible.builtin
        # only, without the collection: the role meta does not apply to
        # them
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main = top / "metrics"
            subrole = main / "roles" / "pcp"
            for role in (main, subrole):
                (role / "tasks").mkdir(parents=True)
            (subrole / "action_plugins").mkdir(parents=True)
            (subrole / "action_plugins" / "debug.py").write_text(
                "from ansible.plugins.action import ActionBase\n"
            )
            (main / "meta").mkdir()
            (main / "meta" / "main.yml").write_text(
                f"---\ncollections: [{prefix}]\ndependencies: []\n"
            )
            (main / "tasks" / "main.yml").write_text("- debug: {msg: hi}\n")
            (subrole / "tasks" / "main.yml").write_text("- debug: {msg: hi}\n")
            (main / "tests").mkdir()
            (main / "tests" / "play.yml").write_text(
                "- hosts: all\n  gather_facts: false\n  tasks:\n"
                "    - debug:\n        msg: hi\n"
            )
            collections = self.convert_plugin_test_role(top, main)
            dest = collections / "ansible_collections" / namespace / collection_name
            play = (dest / "tests" / "metrics" / "play.yml").read_text()
            self.assertIn("ansible.builtin.debug:", play)
            self.assertNotIn(prefixdot + "debug:", play)

    def test_task_list_play_key_module(self):
        """A module named like a play key - e.g. hosts - is a task action
        in a role task list, so it is qualified with the collection
        prefix, while the same key stays a play key in a playbook of the
        tests dir - the play is not treated as a task action, but its
        tasks are: a task of the play which calls the module is
        qualified.  A task list file nested inside a tasks dir of the
        tests tree - e.g. tests/tasks/fixtures - is a task list too,
        even though its basename is not the name of a task list dir."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main = top / "metrics"
            (main / "tasks").mkdir(parents=True)
            (main / "library").mkdir()
            (main / "tests").mkdir()
            (main / "library" / "hosts.py").write_text("DOC = {}\n")
            (main / "tasks" / "main.yml").write_text(
                "- name: call the module named like a play key\n"
                "  hosts:\n"
                "    msg: hi\n"
            )
            (main / "tests" / "test.yml").write_text(
                "- name: a playbook\n"
                "  hosts: all\n"
                "  tasks:\n"
                "    - name: a task of the play\n"
                "      debug:\n"
                "        msg: hi\n"
                "    - name: a task of the play calls the module\n"
                "      hosts:\n"
                "        msg: hi\n"
            )
            # a task list fragment nested inside the tasks dir of the
            # tests tree - its basename is not a task list dir name
            fixtures = main / "tests" / "tasks" / "fixtures"
            fixtures.mkdir(parents=True)
            (fixtures / "frag.yml").write_text(
                "- name: a task of a nested task list\n" "  hosts:\n" "    msg: hi\n"
            )
            collections = self.convert_plugin_test_role(top, main)
            dest = collections / "ansible_collections" / namespace / collection_name
            tasks = (dest / "roles" / "metrics" / "tasks" / "main.yml").read_text()
            self.assertIn(prefixdot + "hosts:", tasks)
            self.assertNotIn("\n  hosts:", tasks)
            playbook = (dest / "tests" / "metrics" / "test.yml").read_text()
            # the play key of the play itself stays a play key
            self.assertIn("hosts: all", playbook)
            self.assertIn("debug:", playbook)
            # the task of the play is classified as a task: its call of
            # the module named like a play key is qualified with the
            # collection prefix
            self.assertIn(prefixdot + "hosts:", playbook)
            # the nested task list fragment is treated as a task list:
            # its call of the module is qualified too
            frag = (
                dest / "tests" / "metrics" / "tasks" / "fixtures" / "frag.yml"
            ).read_text()
            self.assertIn(prefixdot + "hosts:", frag)
            self.assertNotIn("hosts: all", frag)

    def test_plugin_symlink_shared_across_roles(self):
        """A symlink plugin whose target is outside the module_utils dirs
        is shared by the roles of the conversion when the destination
        link is the planned link - the link with the same target - and
        not when the target file has a different content: the link is
        compared with the destination link, not the source file it
        resolves to with its collection copy.  The link between the
        converted plugin directories - a library module linked to the
        action plugin of its role - is rewritten to the relocated
        target, which resolves to the copied action plugin."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"
        for case in ("identical", "different content"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                main = top / "metrics"
                subrole = main / "roles" / "sub"
                for role in (main, subrole):
                    (role / "tasks").mkdir(parents=True)
                    (role / "action_plugins").mkdir(parents=True)
                    (role / "library").mkdir(parents=True)
                    (role / "action_plugins" / "foo.py").write_text(
                        "VALUE = 2\n"
                        if case == "different content" and role is subrole
                        else "VALUE = 1\n"
                    )
                    (role / "library" / "foo.py").symlink_to("../action_plugins/foo.py")
                    (role / "tasks" / "main.yml").write_text("- foo: {}\n")
                result = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "--role",
                        "metrics",
                        "--new-role",
                        "metrics",
                        "--src-path",
                        str(main),
                        "--dest-path",
                        str(top / "collections"),
                        "--namespace",
                        namespace,
                        "--collection",
                        collection_name,
                        "--subrole-prefix",
                        "private_metrics_subrole_",
                    ],
                    capture_output=True,
                    text=True,
                )
                dest = (
                    top
                    / "collections"
                    / "ansible_collections"
                    / namespace
                    / collection_name
                )
                modules = dest / "plugins" / "modules" / "foo.py"
                if case == "identical":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("must be renamed", result.stderr)
                    self.assertTrue(modules.is_symlink())
                    # the link is rewritten to the relocated target of
                    # the action plugin - the action plugins of the role
                    # are copied to plugins/action/ - and it resolves to
                    # the copied action plugin, which exists
                    self.assertEqual(os.readlink(modules), "../action/foo.py")
                    action = dest / "plugins" / "action" / "foo.py"
                    self.assertTrue(action.is_file())
                    self.assertEqual(modules.resolve(), action.resolve())
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("one of the plugins must be renamed", result.stderr)

    def test_plugin_module_action_pair_cross_role(self):
        """A module of one role and an action plugin of another role
        with the same callable name are copied to different plugin
        directories of the collection - plugins/modules/ and
        plugins/action/ - so the per-destination collision check cannot
        see them, but at the runtime they form a module/action pair:
        the action plugin executes the tasks which call the module.  A
        pair shipped by the same role is intentional and preserved -
        also when another role ships one of its plugins with the same
        content, which is shared - while a module of one role paired
        with an action plugin of another role is a collision, which is
        rejected: one of the plugins must be renamed."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"
        # case -> (the roles which ship the module library/foo.py, the
        # roles which ship the action plugin action_plugins/foo.py, the
        # expected return code of the conversion)
        cases = {
            # the main role ships the module, the sub-role ships the
            # action plugin - no role ships both
            "cross-role pair": ({"main"}, {"sub"}, 1),
            # the sub-role ships both - an intentional module/action
            # pair
            "same-role pair": ({"sub"}, {"sub"}, 0),
            # the main role ships both, and the sub-role shares its
            # module with the same content
            "shared module": ({"main", "sub"}, {"main"}, 0),
        }
        for case, (module_roles, action_roles, code) in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                main = top / "metrics"
                subrole = main / "roles" / "sub"
                roles = {"main": main, "sub": subrole}
                for role in (main, subrole):
                    (role / "tasks").mkdir(parents=True)
                    (role / "library").mkdir(parents=True)
                    (role / "action_plugins").mkdir(parents=True)
                    (role / "tasks" / "main.yml").write_text("- debug: {}\n")
                (main / "library" / "keep.py").write_text("# keep\n")
                (subrole / "library" / "keepsub.py").write_text("# keepsub\n")
                for name in module_roles:
                    (roles[name] / "library" / "foo.py").write_text("# module foo\n")
                for name in action_roles:
                    (roles[name] / "action_plugins" / "foo.py").write_text(
                        "# action foo\n"
                    )
                result = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "--role",
                        "metrics",
                        "--new-role",
                        "metrics",
                        "--src-path",
                        str(main),
                        "--dest-path",
                        str(top / "collections"),
                        "--namespace",
                        namespace,
                        "--collection",
                        collection_name,
                        "--subrole-prefix",
                        "private_metrics_subrole_",
                    ],
                    capture_output=True,
                    text=True,
                )
                dest = (
                    top
                    / "collections"
                    / "ansible_collections"
                    / namespace
                    / collection_name
                )
                modules = dest / "plugins" / "modules" / "foo.py"
                action = dest / "plugins" / "action" / "foo.py"
                self.assertEqual(result.returncode, code, result.stderr)
                if code:
                    # the cross-role pair is rejected
                    self.assertIn("one of the plugins must be renamed", result.stderr)
                    self.assertIn(
                        "the collection would pair the action plugin with the "
                        "module of another role",
                        result.stderr,
                    )
                else:
                    # the intentional pair is shipped
                    self.assertTrue(
                        modules.is_file() and action.is_file(),
                        f"{modules} + {action}",
                    )

    def test_plugin_ownership_shared_across_conversions(self):
        """The release builder converts each role of the collection with
        its own invocation of the converter, so the ownership of the
        plugin destinations is persisted in the state file of the
        collection tree, and shared across the conversions: a plugin of
        a later role with the same name but a different content at a
        destination owned by another role is rejected - previously it
        silently overwrote the plugin of the earlier role - and so is a
        plugin shared with another role but rewritten differently,
        because each role has its own module_utils - previously the
        rewrite of the later role overwrote the rewrite of the earlier
        one - while the same owner may update its own plugins, and
        genuinely identical output - a plugin with the same content, or
        a shared plugin rewritten identically, because it imports a
        shared module_utils sub-directory - is shared.  The records of
        the owners which are absent from a conversion whose files are
        missing from the collection are retained until their files are
        reconciled: a differing plugin of another role is rejected, a
        plugin with the same original source replaces the missing file
        while the record keeps its owner, and an allowed duplicate
        replaces the file and takes the record over."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"

        def convert(role, src, dest, env_extra=None):
            env = dict(os.environ)
            # the environment-based duplicate allowance is set only
            # when a case asks for it
            env.pop("COLLECTION_DUPLICATE_PLUGINS", None)
            if env_extra:
                env.update(env_extra)
            return subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--role",
                    role,
                    "--new-role",
                    role,
                    "--src-path",
                    str(src),
                    "--dest-path",
                    str(dest),
                    "--namespace",
                    namespace,
                    "--collection",
                    collection_name,
                    "--subrole-prefix",
                    "",
                ],
                capture_output=True,
                text=True,
                env=env,
            )

        def make_role(top, name, module_text=None, util_rel=None, util_text=None):
            role = top / "src" / "linux-system-roles" / name
            (role / "tasks").mkdir(parents=True)
            (role / "library").mkdir(parents=True)
            (role / "tasks" / "main.yml").write_text("- debug: {}\n")
            if module_text is not None:
                (role / "library" / "mod.py").write_text(module_text)
            if util_rel is not None:
                util = role / "module_utils" / util_rel
                util.parent.mkdir(parents=True)
                util.write_text(util_text)
            return role

        def plugin_dest(top):
            return (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
                / "plugins"
                / "modules"
                / "mod.py"
            )

        def state_entry(top):
            # the ownership record of the plugin destination of the
            # cases - see _load_plugin_ownership
            state = json.loads(
                (top / "collections" / ".lsr_role2collection_state.json").read_text()
            )
            return state[f"{namespace}.{collection_name}"]["plugins"].get(
                "plugins/modules/mod.py"
            )

        cases = (
            # the second role ships the same plugin name with a
            # different content - rejected
            "different content",
            # the same role is converted again with an updated plugin -
            # the update is allowed
            "same owner update",
            # the second role ships the same plugin content - shared
            "identical output",
            # the second role shares the plugin, but the imports are
            # rewritten differently - rejected
            "rewritten differently",
            # the second role shares the plugin and its module_utils
            # sub-directory - the rewrites are identical - shared
            "rewritten identically",
            # the plugin file of the earlier role is missing from the
            # collection, and the second role ships no plugin - the
            # record of the absent owner is retained
            "missing file record retained",
            # the plugin file of the earlier role is missing - a plugin
            # of the second role with a different content is rejected,
            # and the record is retained
            "missing file different content",
            # the plugin file of the earlier role is missing - the
            # second role ships the same original source - the file is
            # replaced, and the record keeps its owner
            "missing file identical content",
            # the plugin file of the earlier role is missing - the
            # owner itself supplies the file again
            "missing file owner resupplies",
            # the plugin file of the earlier role is missing - the
            # second role ships the same plugin source with its own
            # module_utils - the file is replaced with its rewrite
            "missing file rewritten",
            # the plugin file of the earlier role is missing - an
            # allowed duplicate plugin of the second role replaces the
            # file and takes the record over
            "missing file allowed duplicate",
        )
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                if case == "rewritten differently":
                    module_text = "import ansible.module_utils.util\n"
                    metrics = make_role(
                        top, "metrics", module_text, "util.py", "VALUE = 1\n"
                    )
                    other = make_role(
                        top, "other", module_text, "util.py", "VALUE = 2\n"
                    )
                elif case == "rewritten identically":
                    module_text = "import ansible.module_utils.common.util\n"
                    metrics = make_role(
                        top, "metrics", module_text, "common/util.py", "VALUE = 1\n"
                    )
                    other = make_role(
                        top, "other", module_text, "common/util.py", "VALUE = 1\n"
                    )
                elif case == "missing file rewritten":
                    module_text = "import ansible.module_utils.util\n"
                    metrics = make_role(
                        top, "metrics", module_text, "util.py", "VALUE = 1\n"
                    )
                    other = make_role(
                        top, "other", module_text, "util.py", "VALUE = 2\n"
                    )
                elif case == "missing file record retained":
                    metrics = make_role(top, "metrics", "VALUE = 1\n")
                    other = make_role(top, "other")
                elif case == "missing file different content":
                    metrics = make_role(top, "metrics", "VALUE = 1\n")
                    other = make_role(top, "other", "VALUE = 2\n")
                elif case == "missing file allowed duplicate":
                    metrics = make_role(top, "metrics", "VALUE = 1\n")
                    other = make_role(top, "other", "VALUE = 2\n")
                else:
                    metrics = make_role(top, "metrics", "VALUE = 1\n")
                    other = make_role(top, "other", "VALUE = 1\n")
                result = convert("metrics", metrics, collections)
                self.assertEqual(result.returncode, 0, result.stderr)
                # the state file of the collection tree holds the
                # ownership of the plugin destinations
                self.assertTrue(
                    (collections / ".lsr_role2collection_state.json").is_file()
                )
                if case == "same owner update":
                    metrics.joinpath("library", "mod.py").write_text("VALUE = 2\n")
                elif case == "different content":
                    other.joinpath("library", "mod.py").write_text("VALUE = 2\n")
                elif case.startswith("missing file"):
                    # the plugin file is missing from the collection,
                    # while its ownership record stays in the state
                    plugin_dest(top).unlink()
                result = convert(
                    (
                        "metrics"
                        if case
                        in ("same owner update", "missing file owner resupplies")
                        else "other"
                    ),
                    (
                        metrics
                        if case
                        in ("same owner update", "missing file owner resupplies")
                        else other
                    ),
                    collections,
                    env_extra=(
                        {"COLLECTION_DUPLICATE_PLUGINS": "mod.py"}
                        if case == "missing file allowed duplicate"
                        else None
                    ),
                )
                if case in (
                    "different content",
                    "rewritten differently",
                    "missing file different content",
                ):
                    # the differing output at a destination owned by
                    # another role is rejected
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("one of the plugins must be renamed", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                text = None
                if case in (
                    "missing file record retained",
                    "missing file different content",
                ):
                    # the record of the absent owner is retained, and a
                    # copy which is not accepted leaves no file behind
                    self.assertFalse(plugin_dest(top).exists())
                else:
                    text = plugin_dest(top).read_text()
                if case == "different content":
                    # the plugin of the first role is kept
                    self.assertIn("VALUE = 1", text)
                elif case == "same owner update":
                    # the plugin of the same owner is updated
                    self.assertIn("VALUE = 2", text)
                elif case == "rewritten differently":
                    # the rewrite of the first role is kept
                    self.assertIn("module_utils.metrics.util", text)
                elif case == "rewritten identically":
                    # the shared plugin keeps the identical rewrite
                    self.assertIn("module_utils.common.util", text)
                elif case == "missing file identical content":
                    # the missing file is replaced with the same source
                    self.assertIn("VALUE = 1", text)
                elif case == "missing file owner resupplies":
                    # the owner supplies its file again
                    self.assertIn("VALUE = 1", text)
                elif case == "missing file rewritten":
                    # the missing file is replaced with the rewrite of
                    # the role which supplied it
                    self.assertIn("module_utils.other.util", text)
                elif case == "missing file allowed duplicate":
                    # the allowed duplicate replaces the missing file
                    self.assertIn("VALUE = 2", text)
                if case.startswith("missing file"):
                    # the record of the missing file is retained until
                    # its file is reconciled - an allowed duplicate
                    # which replaced the file takes the record over
                    entry = state_entry(top)
                    self.assertIsNotNone(entry)
                    expected_owner = (
                        "other"
                        if case == "missing file allowed duplicate"
                        else "metrics"
                    )
                    self.assertEqual(entry.get("owner"), expected_owner)

    def test_plugin_ownership_state_save_failure(self):
        """A failure to save the plugin ownership state fails the
        conversion: the state coordinates the conversions of the roles
        of the collection - a conversion whose state was not saved
        would let the later conversions overwrite its plugins and take
        over the bare builtin names its tasks call.  The state file is
        written atomically - to a temporary file in the same directory,
        renamed over the state file - so a failed save leaves the
        previous, usable state file in place, never a partial or
        unusable one, and no temporary file is left behind; the state
        is committed only after the collection changes of the
        conversion succeeded."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"

        def make_role(top):
            role = top / "src" / "linux-system-roles" / "metrics"
            (role / "tasks").mkdir(parents=True)
            (role / "tasks" / "main.yml").write_text("- debug: {msg: hi}\n")
            (role / "library").mkdir()
            (role / "library" / "mod.py").write_text("# mod\n")
            return role

        def convert(role, dest):
            return subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--role",
                    "metrics",
                    "--new-role",
                    "metrics",
                    "--src-path",
                    str(role),
                    "--dest-path",
                    str(dest),
                    "--namespace",
                    namespace,
                    "--collection",
                    collection_name,
                    "--subrole-prefix",
                    "",
                ],
                capture_output=True,
                text=True,
            )

        with self.subTest(case="failed save fails the conversion"):
            if os.geteuid() != 0:
                # root writes into a read-only directory too
                with tempfile.TemporaryDirectory() as tmpdir:
                    top = Path(tmpdir)
                    role = make_role(top)
                    collections = top / "collections"
                    # the collection directory of an earlier
                    # conversion of the collection is already there,
                    # and the root of the collections tree is made
                    # read-only: everything the conversion writes
                    # lives in the collection directory, except the
                    # state file, whose temporary file cannot be
                    # written - only the save fails
                    collection_dir = (
                        collections
                        / "ansible_collections"
                        / namespace
                        / collection_name
                    )
                    collection_dir.mkdir(parents=True)
                    collections.chmod(0o555)
                    try:
                        result = convert(role, collections)
                    finally:
                        collections.chmod(0o755)
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.returncode, errno.EIO, result.stderr)
                    self.assertIn(
                        "Could not save the plugin ownership state", result.stderr
                    )
                    # the collection was converted, but the state was
                    # not saved - no state file, no temporary file
                    self.assertFalse(
                        (collections / ".lsr_role2collection_state.json").exists()
                    )
                    self.assertEqual(
                        [p.name for p in collections.iterdir()],
                        ["ansible_collections"],
                    )

        with self.subTest(case="atomic save"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                role = make_role(top)
                collections = top / "collections"
                result = convert(role, collections)
                self.assertEqual(result.returncode, 0, result.stderr)
                state_path = collections / ".lsr_role2collection_state.json"
                # the state file holds valid JSON, and no temporary
                # file is left behind
                state = json.loads(state_path.read_text())
                self.assertIsInstance(state, dict)
                self.assertEqual(
                    [p.name for p in collections.iterdir() if p.name.endswith(".tmp")],
                    [],
                )
                # a failing rename preserves the previous, usable state
                # file: the save raises, and the state file is unchanged
                before = state_path.read_text()
                collection_dir = (
                    collections / "ansible_collections" / namespace / collection_name
                )
                with patch(
                    "lsr_role2collection.os.replace",
                    side_effect=OSError("simulated rename failure"),
                ):
                    with self.assertRaises(OSError):
                        _save_plugin_ownership(
                            collections,
                            collection_dir,
                            namespace + "." + collection_name,
                            {},
                            set(),
                            set(),
                            state,
                        )
                self.assertEqual(state_path.read_text(), before)
                self.assertEqual(
                    [p.name for p in collections.iterdir() if p.name.endswith(".tmp")],
                    [],
                )

    def test_plugin_ownership_state_load_failure(self):
        """A state file of the collection tree which is present but
        cannot be used - it cannot be read, or it does not hold valid
        JSON, or its JSON is not an object - fails the conversion
        before any plugin is copied, with the state file left as it
        is: the state coordinates the conversions of the roles of the
        collection, so the conversion must not fall back to an empty
        state - the save-back at its end would replace the file with
        the records of this conversion alone, destroying the records
        of the other collections of the tree.  A state file which
        does not exist is the first conversion of the tree, which
        starts from an empty state."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"

        def make_role(top):
            role = top / "src" / "linux-system-roles" / "metrics"
            (role / "tasks").mkdir(parents=True)
            (role / "tasks" / "main.yml").write_text("- debug: {msg: hi}\n")
            (role / "library").mkdir()
            (role / "library" / "mod.py").write_text("# mod\n")
            return role

        def convert(role, dest):
            return subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--role",
                    "metrics",
                    "--new-role",
                    "metrics",
                    "--src-path",
                    str(role),
                    "--dest-path",
                    str(dest),
                    "--namespace",
                    namespace,
                    "--collection",
                    collection_name,
                    "--subrole-prefix",
                    "",
                ],
                capture_output=True,
                text=True,
            )

        # the records of another collection of the tree, which the
        # unusable state file holds - falling back to an empty state
        # would let the save-back destroy them
        other_state = (
            '{"other.vendor": {"plugins": {"plugins/modules/other.py": '
            '{"owner": "otherrole", "source": "616263"}}}, '
            '"builtin_usage": {}}'
        )
        # (label, the text of the state file or None, the mode of the
        # setup: None writes the text, "dir" puts a directory at the
        # path of the state file, a number writes the text and makes
        # the file unreadable)
        cases = (
            # valid JSON followed by trailing garbage - the records of
            # the other collection are still in the text, but
            # json.loads rejects it
            ("corrupt json", other_state + " trailing", None),
            # the state file holds valid JSON which is not an object
            ("non-dict json", "[1, 2, 3]\n", None),
            # the state file cannot be read - a directory at its path
            ("directory at the state path", None, "dir"),
            # the state file cannot be read - its permissions
            ("unreadable state file", other_state, 0o000),
        )
        for label, content, mode in cases:
            with self.subTest(case=label):
                if mode == 0o000 and os.geteuid() == 0:
                    # root reads a file without permissions too
                    continue
                with tempfile.TemporaryDirectory() as tmpdir:
                    top = Path(tmpdir)
                    role = make_role(top)
                    collections = top / "collections"
                    collections.mkdir()
                    state_path = collections / ".lsr_role2collection_state.json"
                    if mode == "dir":
                        state_path.mkdir()
                    elif mode is None:
                        state_path.write_text(content)
                    else:
                        state_path.write_text(content)
                        state_path.chmod(mode)
                    result = convert(role, collections)
                    # the conversion fails with the status of the
                    # unusable state, before any plugin is copied
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.returncode, errno.EIO, result.stderr)
                    if label == "non-dict json":
                        self.assertIn("The plugin ownership state", result.stderr)
                        self.assertIn("is not an object", result.stderr)
                    else:
                        self.assertIn(
                            "Could not load the plugin ownership state",
                            result.stderr,
                        )
                    # the state file is left as it is
                    if mode == "dir":
                        self.assertTrue(state_path.is_dir())
                    else:
                        if mode is not None:
                            state_path.chmod(0o644)
                        self.assertEqual(state_path.read_text(), content)
                    # no plugin was copied
                    self.assertFalse(
                        (
                            collections
                            / "ansible_collections"
                            / namespace
                            / collection_name
                            / "plugins"
                        ).exists()
                    )

    def test_duplicate_plugins(self):
        """Several roles of the collection may ship a plugin as a
        duplicate which is expected and ok - e.g. library/
        sr_fingerprint.py, which every role ships: the file name of the
        plugin is marked with --duplicate-plugins, which may be
        specified multiple times - the first conversion of the
        collection copies the plugin, and the conversions of the other
        roles skip their copy of it, instead of reporting a collision;
        the role which owns the plugin may still update it.  The system
        roles duplicate plugins - sr_fingerprint.py and
        ini_file_python_36.py - are the default of the flag, so they
        are skipped without it.  The COLLECTION_DUPLICATE_PLUGINS
        environment variable - a comma delimited list of file names -
        adds to the allowed duplicates, as the flag does."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"

        def convert(role, src, dest, duplicates=(), env_duplicates=None):
            cmd = [
                sys.executable,
                str(script),
                "--role",
                role,
                "--new-role",
                role,
                "--src-path",
                str(src),
                "--dest-path",
                str(dest),
                "--namespace",
                namespace,
                "--collection",
                collection_name,
                "--subrole-prefix",
                "",
            ]
            for name in duplicates:
                cmd += ["--duplicate-plugins", name]
            # the inherited environment must not leak an allowance of
            # duplicate plugins into the test: the variable is removed
            # by default, and set only when the test itself specifies
            # the environment-based allowance
            env = dict(os.environ, LSR_INFO="true")
            env.pop("COLLECTION_DUPLICATE_PLUGINS", None)
            if env_duplicates is not None:
                env["COLLECTION_DUPLICATE_PLUGINS"] = env_duplicates
            return subprocess.run(cmd, capture_output=True, text=True, env=env)

        def make_role(top, name, module_text, module="mod.py"):
            role = top / "src" / "linux-system-roles" / name
            (role / "tasks").mkdir(parents=True)
            (role / "tasks" / "main.yml").write_text(
                "- " + module.split(".")[0] + ":\n"
            )
            (role / "library").mkdir(parents=True)
            (role / "library" / module).write_text(module_text)
            return role

        def plugin_dest(top, module="mod.py"):
            return (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
                / "plugins"
                / "modules"
                / module
            )

        def plugin_state_owner(collections, module="mod.py"):
            state = json.loads(
                (collections / ".lsr_role2collection_state.json").read_text()
            )
            return state[prefix]["plugins"]["plugins/modules/" + module]["owner"]

        cases = (
            # the second role ships the same plugin name with a
            # different content - an allowed duplicate - skipped
            "different content allowed",
            # the same plugin name with a different content, not marked
            # as an allowed duplicate by the second conversion -
            # rejected
            "no flag rejected",
            # the plugin file name is added to the allowed duplicates
            # with the COLLECTION_DUPLICATE_PLUGINS environment
            # variable, a comma delimited list, without the flag
            "env var duplicates",
            # the same role is converted again with an updated plugin -
            # the update is allowed
            "owner update",
            # the second role ships the same plugin content - shared
            "identical content",
            # the main role and its sub-role ship the same plugin name
            # with a different content - the copy of the main role,
            # which is converted first, is kept
            "sub-role duplicate",
            # the system roles duplicate plugins are allowed by the
            # default of --duplicate-plugins, without the flag
            "default plugins",
        )
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                if case == "sub-role duplicate":
                    kdump = top / "src" / "linux-system-roles" / "kdump"
                    (kdump / "tasks").mkdir(parents=True)
                    (kdump / "tasks" / "main.yml").write_text("- mod:\n")
                    (kdump / "library").mkdir(parents=True)
                    (kdump / "library" / "mod.py").write_text("VALUE = 1\n")
                    sub = kdump / "roles" / "subkdump"
                    (sub / "tasks").mkdir(parents=True)
                    (sub / "tasks" / "main.yml").write_text("- debug: {}\n")
                    (sub / "library").mkdir(parents=True)
                    (sub / "library" / "mod.py").write_text("VALUE = 2\n")
                    result = convert("kdump", kdump, collections, ["mod.py"])
                elif case == "default plugins":
                    metrics = make_role(
                        top, "metrics", "VALUE = 1\n", module="sr_fingerprint.py"
                    )
                    result = convert("metrics", metrics, collections)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    other = make_role(
                        top, "other", "VALUE = 2\n", module="sr_fingerprint.py"
                    )
                    result = convert("other", other, collections)
                else:
                    metrics = make_role(top, "metrics", "VALUE = 1\n")
                    result = convert("metrics", metrics, collections, ["mod.py"])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if case == "owner update":
                        metrics.joinpath("library", "mod.py").write_text("VALUE = 2\n")
                        result = convert("metrics", metrics, collections, ["mod.py"])
                    elif case == "different content allowed":
                        other = make_role(top, "other", "VALUE = 2\n")
                        result = convert("other", other, collections, ["mod.py"])
                    elif case == "no flag rejected":
                        other = make_role(top, "other", "VALUE = 2\n")
                        result = convert("other", other, collections)
                    elif case == "env var duplicates":
                        other = make_role(top, "other", "VALUE = 2\n")
                        result = convert(
                            "other",
                            other,
                            collections,
                            env_duplicates="other_util.py, mod.py",
                        )
                    else:
                        other = make_role(top, "other", "VALUE = 1\n")
                        result = convert("other", other, collections, ["mod.py"])
                if case == "no flag rejected":
                    # the differing output at a destination owned by
                    # another role is rejected
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("one of the plugins must be renamed", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                module = "sr_fingerprint.py" if case == "default plugins" else "mod.py"
                text = plugin_dest(top, module).read_text()
                if case == "owner update":
                    # the plugin of the same owner is updated
                    self.assertIn("VALUE = 2", text)
                else:
                    # the plugin of the first role is kept
                    self.assertIn("VALUE = 1", text)
                    self.assertNotIn("VALUE = 2", text)
                if case == "different content allowed":
                    # the skip is logged, the ownership of the plugin
                    # stays with the first role, and the tasks of the
                    # second role still call the plugin of the
                    # collection
                    self.assertIn("Skipping plugin", result.stderr)
                    self.assertIn("an allowed duplicate plugin", result.stderr)
                    self.assertEqual(plugin_state_owner(collections), "metrics")
                    tasks = (
                        top
                        / "collections"
                        / "ansible_collections"
                        / namespace
                        / collection_name
                        / "roles"
                        / "other"
                        / "tasks"
                        / "main.yml"
                    ).read_text()
                    self.assertIn(prefixdot + "mod:", tasks)
                if case == "default plugins":
                    # the skip of the default duplicate plugin is
                    # logged, and the ownership stays with the first
                    # role
                    self.assertIn("Skipping plugin", result.stderr)
                    self.assertIn("sr_fingerprint.py", result.stderr)
                    self.assertEqual(plugin_state_owner(collections, module), "metrics")
                if case == "env var duplicates":
                    # the skip from the environment variable is logged,
                    # and the ownership stays with the first role
                    self.assertIn("Skipping plugin", result.stderr)
                    self.assertEqual(plugin_state_owner(collections), "metrics")

    def test_duplicate_plugins_external_link(self):
        """The duplicate plugin allowance matches the name of the plugin
        which the role SHIPS - the name of its library entry - not the
        name of the file which implements it, when the plugin is a link
        to a file outside the plugin directories of the roles of the
        conversion - e.g. a module of a sub-role linked to the plugins
        directory of its repository, as ansible-pcp links pcp_push.py -
        see _resolved_plugin_link: the copy follows the link, while the
        shipped name and the reports keep naming the plugin of the
        role.  Both checks of the allowance are covered: the skip of an
        allowed duplicate of a plugin which another role of the
        conversion already copied, and the replacement of the missing
        file of a role of another conversion of the collection with the
        real file the link points at."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"

        def convert(role, src, dest, duplicates=()):
            cmd = [
                sys.executable,
                str(script),
                "--role",
                role,
                "--new-role",
                role,
                "--src-path",
                str(src),
                "--dest-path",
                str(dest),
                "--namespace",
                namespace,
                "--collection",
                collection_name,
                "--subrole-prefix",
                "",
            ]
            for name in duplicates:
                cmd += ["--duplicate-plugins", name]
            env = dict(os.environ, LSR_INFO="true")
            env.pop("COLLECTION_DUPLICATE_PLUGINS", None)
            return subprocess.run(cmd, capture_output=True, text=True, env=env)

        def make_role(top, name, module_text):
            role = top / "src" / "linux-system-roles" / name
            (role / "tasks").mkdir(parents=True)
            (role / "tasks" / "main.yml").write_text("- mod:\n")
            (role / "library").mkdir(parents=True)
            # the plugin is a link to a file outside the plugin
            # directories of the roles of the conversion, whose name
            # differs from the name of the shipped plugin
            impl = role / "vendor" / "impls" / "mod_impl.py"
            impl.parent.mkdir(parents=True)
            impl.write_text(module_text)
            (role / "library" / "mod.py").symlink_to("../vendor/impls/mod_impl.py")
            return role

        def plugin_dest(top):
            return (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
                / "plugins"
                / "modules"
                / "mod.py"
            )

        def state_owner(collections):
            state = json.loads(
                (collections / ".lsr_role2collection_state.json").read_text()
            )
            return state[prefix]["plugins"]["plugins/modules/mod.py"]["owner"]

        with self.subTest(
            "sub-role duplicate"
        ), tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            collections = top / "collections"
            kdump = top / "src" / "linux-system-roles" / "kdump"
            (kdump / "tasks").mkdir(parents=True)
            (kdump / "tasks" / "main.yml").write_text("- mod:\n")
            (kdump / "library").mkdir(parents=True)
            (kdump / "library" / "mod.py").write_text("VALUE = 1\n")
            sub = kdump / "roles" / "subkdump"
            (sub / "tasks").mkdir(parents=True)
            (sub / "tasks" / "main.yml").write_text("- debug: {}\n")
            (sub / "library").mkdir(parents=True)
            impl = sub / "vendor" / "impls" / "mod_impl.py"
            impl.parent.mkdir(parents=True)
            impl.write_text("VALUE = 2\n")
            (sub / "library" / "mod.py").symlink_to("../vendor/impls/mod_impl.py")
            result = convert("kdump", kdump, collections, ["mod.py"])
            # the allowed duplicate is skipped, not reported as a
            # collision, and the copy of the main role is kept
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("must be renamed", result.stderr)
            self.assertIn("Skipping plugin", result.stderr)
            # the skip is reported with the shipped plugin - the link
            # of the sub-role - not with the file which implements it
            self.assertIn(os.path.join("library", "mod.py"), result.stderr)
            self.assertNotIn("mod_impl.py", result.stderr)
            self.assertEqual(plugin_dest(top).read_text(), "VALUE = 1\n")
            self.assertEqual(state_owner(collections), "kdump")

        with self.subTest("missing file"), tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            collections = top / "collections"
            metrics = top / "src" / "linux-system-roles" / "metrics"
            (metrics / "tasks").mkdir(parents=True)
            (metrics / "tasks" / "main.yml").write_text("- mod:\n")
            (metrics / "library").mkdir(parents=True)
            (metrics / "library" / "mod.py").write_text("VALUE = 1\n")
            result = convert("metrics", metrics, collections)
            self.assertEqual(result.returncode, 0, result.stderr)
            # the plugin file of the earlier role is missing from the
            # collection, while its ownership record stays in the state
            plugin_dest(top).unlink()
            other = make_role(top, "other", "VALUE = 2\n")
            result = convert("other", other, collections, ["mod.py"])
            # the allowed duplicate replaces the missing file - with
            # the real file the link points at, not with the link -
            # and takes the record over
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("must be renamed", result.stderr)
            self.assertFalse(plugin_dest(top).is_symlink())
            self.assertEqual(plugin_dest(top).read_text(), "VALUE = 2\n")
            self.assertEqual(state_owner(collections), "other")

    def test_builtin_task_names_collection_wide(self):
        """A task of a role of the collection without an explicit
        collections keyword resolves its bare action names against the
        collection first, so a plugin of the collection with the name of
        a builtin plugin takes over the bare name which a role meant as
        the builtin.  The release builder converts each role of the
        collection with its own invocation of the converter, so the
        conflict check must cover the assembled collection, not only
        the role being converted and its sub-roles: the bare builtin
        names which the tasks of this conversion leave unqualified are
        recorded in the state of the collection tree, so a later
        conversion which ships a plugin with such a name is rejected -
        previously it silently took the name over - and the plugins
        shipped by the earlier conversions are loaded from the state,
        so the tasks of a role converted after such a plugin are
        qualified with ansible.builtin.  A role which ships a
        builtin-named plugin itself keeps calling it with its
        collection FQCN, and a task which does not search the
        collection - a task of a playbook copied outside the
        collection tree, with --tests-dest-path, or a task with an
        explicit collections keyword which does not list the
        collection - is not affected by its plugins, so its bare name
        is not recorded, while the tasks of a playbook copied into the
        collection tree search the collection on modern ansible-core,
        which infers the collection from the location of the tasks, so
        their bare names are recorded too."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"

        def convert(role, src, dest, tests_dest=None):
            return subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--role",
                    role,
                    "--new-role",
                    role,
                    "--src-path",
                    str(src),
                    "--dest-path",
                    str(dest),
                    "--namespace",
                    namespace,
                    "--collection",
                    collection_name,
                    "--subrole-prefix",
                    "",
                ]
                + (
                    ["--tests-dest-path", str(tests_dest)]
                    if tests_dest is not None
                    else []
                ),
                capture_output=True,
                text=True,
            )

        def make_role(top, name, tasks, action_debug=False, module_ping=False):
            role = top / "src" / "linux-system-roles" / name
            (role / "tasks").mkdir(parents=True)
            (role / "tasks" / "main.yml").write_text(tasks)
            if action_debug:
                (role / "action_plugins").mkdir()
                (role / "action_plugins" / "debug.py").write_text("# action debug\n")
            if module_ping:
                (role / "library").mkdir()
                (role / "library" / "ping.py").write_text("# module ping\n")
            return role

        def role_tasks(top, name):
            return (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
                / "roles"
                / name
                / "tasks"
                / "main.yml"
            )

        # the tasks of the role converted first call the builtins with
        # their bare names
        alpha_tasks = "- debug:\n    msg: hello\n- ping:\n"
        # a role which ships plugins with the names of the builtins
        beta = ("beta", "- set_fact: {}\n")
        with self.subTest(case="later shipping rejected"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                alpha = make_role(top, "alpha", alpha_tasks)
                self.assertEqual(convert("alpha", alpha, collections).returncode, 0)
                # the bare builtin names of the tasks are recorded in
                # the state of the collection tree
                state = json.loads(
                    (collections / ".lsr_role2collection_state.json").read_text()
                )
                self.assertEqual(state[prefix]["builtin_usage"].get("debug"), ["alpha"])
                beta_role = make_role(
                    top, beta[0], beta[1], action_debug=True, module_ping=True
                )
                result = convert(beta[0], beta_role, collections)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("one of the plugins must be renamed", result.stderr)
                self.assertIn(
                    "Plugin debug has the name of an Ansible builtin plugin",
                    result.stderr,
                )
                self.assertIn("the tasks of the role(s) alpha", result.stderr)
                # the rejected conversion leaves no plugin files in the
                # collection - the checks run before the plugins are
                # copied
                collection_dir = (
                    collections / "ansible_collections" / namespace / collection_name
                )
                self.assertFalse(
                    (collection_dir / "plugins" / "action" / "debug.py").exists()
                )
                self.assertFalse(
                    (collection_dir / "plugins" / "modules" / "ping.py").exists()
                )

        with self.subTest(case="later tasks qualified"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                beta_role = make_role(
                    top, beta[0], beta[1], action_debug=True, module_ping=True
                )
                self.assertEqual(convert(beta[0], beta_role, collections).returncode, 0)
                alpha = make_role(top, "alpha", alpha_tasks)
                result = convert("alpha", alpha, collections)
                self.assertEqual(result.returncode, 0, result.stderr)
                # the plugins of the other conversions take over the
                # bare names, so they are qualified with ansible.builtin
                text = role_tasks(top, "alpha").read_text()
                self.assertIn("ansible.builtin.debug:", text)
                self.assertIn("ansible.builtin.ping:", text)

        with self.subTest(case="own plugin FQCN"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the role ships the builtin-named plugin itself, and
                # calls it with its bare name - it is qualified with
                # the collection FQCN, and the plugin is not rejected
                gamma = make_role(top, "gamma", "- ping:\n", module_ping=True)
                result = convert("gamma", gamma, collections)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(prefixdot + "ping:", role_tasks(top, "gamma").read_text())
                # the tasks of a role converted after it are qualified
                delta = make_role(top, "delta", "- ping:\n")
                result = convert("delta", delta, collections)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    "ansible.builtin.ping:", role_tasks(top, "delta").read_text()
                )

        with self.subTest(case="not a builtin name"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                alpha = make_role(top, "alpha", alpha_tasks)
                self.assertEqual(convert("alpha", alpha, collections).returncode, 0)
                epsilon = make_role(top, "epsilon", "- set_fact: {}\n")
                (epsilon / "library").mkdir()
                (epsilon / "library" / "sr_util.py").write_text("# util\n")
                result = convert("epsilon", epsilon, collections)
                self.assertEqual(result.returncode, 0, result.stderr)

        with self.subTest(case="in-collection playbook tasks recorded"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the tasks of a playbook copied into the collection
                # tree - the default for the tests - resolve their bare
                # names against the collection on modern ansible-core,
                # which infers the collection from the location of the
                # tasks, so the plugin of the collection would take
                # their bare name over, and it is recorded like the
                # bare names of the tasks of the roles
                eta = make_role(top, "eta", "- set_fact: {}\n")
                (eta / "tests").mkdir()
                (eta / "tests" / "play.yml").write_text(
                    "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
                    "    - debug:\n        msg: hello\n"
                )
                self.assertEqual(convert("eta", eta, collections).returncode, 0)
                state = json.loads(
                    (collections / ".lsr_role2collection_state.json").read_text()
                )
                self.assertEqual(state[prefix]["builtin_usage"].get("debug"), ["eta"])
                beta_role = make_role(top, beta[0], beta[1], action_debug=True)
                result = convert(beta[0], beta_role, collections)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(
                    "Plugin debug has the name of an Ansible builtin plugin",
                    result.stderr,
                )
                self.assertIn("the tasks of the role(s) eta", result.stderr)
                # recording the bare name does not rewrite the
                # playbook - the name is not qualified, only its
                # takeover by a plugin of the collection is rejected
                play = (
                    collections
                    / "ansible_collections"
                    / namespace
                    / collection_name
                    / "tests"
                    / "eta"
                    / "play.yml"
                ).read_text()
                self.assertIn("    - debug:", play)

        with self.subTest(case="example playbook tasks recorded"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the playbooks of the examples are copied into the
                # collection tree, like the tests - their bare builtin
                # names are recorded like the ones of the tests
                iota = make_role(top, "iota", "- set_fact: {}\n")
                (iota / "examples").mkdir()
                (iota / "examples" / "example.yml").write_text(
                    "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
                    "    - debug:\n        msg: hello\n"
                )
                self.assertEqual(convert("iota", iota, collections).returncode, 0)
                state = json.loads(
                    (collections / ".lsr_role2collection_state.json").read_text()
                )
                self.assertEqual(state[prefix]["builtin_usage"].get("debug"), ["iota"])

        with self.subTest(case="playbook conflicting name qualified"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # a plugin of an earlier conversion has the name of a
                # builtin: the bare name in a test playbook copied into
                # the collection tree is qualified with
                # ansible.builtin, like the one in the tasks of a role
                # - the legacy resolution of the playbooks of the role
                # - even though the collection is searched by default
                # on modern ansible-core
                beta_role = make_role(top, beta[0], beta[1], action_debug=True)
                self.assertEqual(convert(beta[0], beta_role, collections).returncode, 0)
                mu = make_role(top, "mu", "- set_fact: {}\n")
                (mu / "tests").mkdir()
                (mu / "tests" / "play.yml").write_text(
                    "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
                    "    - debug:\n        msg: hello\n"
                )
                result = convert("mu", mu, collections)
                self.assertEqual(result.returncode, 0, result.stderr)
                play = (
                    collections
                    / "ansible_collections"
                    / namespace
                    / collection_name
                    / "tests"
                    / "mu"
                    / "play.yml"
                ).read_text()
                self.assertIn("ansible.builtin.debug:", play)

        with self.subTest(case="out-of-tree playbook tasks not recorded"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the tasks of a playbook copied outside the collection
                # tree, with --tests-dest-path, search ansible.builtin
                # only by default, so the plugin of the collection
                # cannot take their bare name over
                eta = make_role(top, "eta", "- set_fact: {}\n")
                (eta / "tests").mkdir()
                (eta / "tests" / "play.yml").write_text(
                    "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
                    "    - debug:\n        msg: hello\n"
                )
                outside = top / "outside"
                result = convert("eta", eta, collections, tests_dest=outside)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((outside / "tests" / "eta" / "play.yml").is_file())
                state = json.loads(
                    (collections / ".lsr_role2collection_state.json").read_text()
                )
                self.assertIsNone(state[prefix]["builtin_usage"].get("debug"))
                beta_role = make_role(top, beta[0], beta[1], action_debug=True)
                result = convert(beta[0], beta_role, collections)
                self.assertEqual(result.returncode, 0, result.stderr)

        with self.subTest(case="external collections not recorded"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the collections keyword of the task does not list the
                # collection, so it does not search it either
                zeta = make_role(
                    top,
                    "zeta",
                    "- debug:\n    msg: hello\n" "  collections: [community.general]\n",
                )
                self.assertEqual(convert("zeta", zeta, collections).returncode, 0)
                beta_role = make_role(top, beta[0], beta[1], action_debug=True)
                result = convert(beta[0], beta_role, collections)
                self.assertEqual(result.returncode, 0, result.stderr)

        with self.subTest(case="builtin before collection not recorded"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the collections keyword lists ansible.builtin before
                # the collection: the builtin resolves the bare name,
                # so a plugin of the collection cannot take it over,
                # and the name is not recorded
                theta = make_role(
                    top,
                    "theta",
                    "- debug:\n    msg: hello\n"
                    f"  collections: [ansible.builtin, {prefix}]\n",
                )
                self.assertEqual(convert("theta", theta, collections).returncode, 0)
                beta_role = make_role(top, beta[0], beta[1], action_debug=True)
                result = convert(beta[0], beta_role, collections)
                self.assertEqual(result.returncode, 0, result.stderr)

        with self.subTest(case="collection after another recorded"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the collections keyword lists the collection - not
                # first, but ansible.builtin is not in the list, so a
                # plugin of the collection may still take the bare name
                # over: it is recorded, and a later conversion which
                # ships such a plugin is rejected
                iota = make_role(
                    top,
                    "iota",
                    "- debug:\n    msg: hello\n"
                    f"  collections: [community.general, {prefix}]\n",
                )
                self.assertEqual(convert("iota", iota, collections).returncode, 0)
                beta_role = make_role(top, beta[0], beta[1], action_debug=True)
                result = convert(beta[0], beta_role, collections)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("one of the plugins must be renamed", result.stderr)

    def test_extra_coll_mapping_builtin_usage(self):
        """The extra collection mappings rename the collections which
        the converted files reference - see file_replace - after the
        YAML transformation: a task whose collections keyword lists a
        collection which a mapping renames to the collection itself
        searches the collection in the final YAML, as if it had named
        the collection directly, so the action analysis of the task -
        the qualification of its conflicting action names and the
        recording of its bare builtin names - uses the mapped
        collections: a builtin name which conflicts with a plugin of
        the collection is qualified with the collection prefix, and a
        bare builtin name is recorded in the state of the collection
        tree, so a later conversion which ships a plugin with the name
        is rejected - previously it silently claimed the builtin the
        earlier role used.  The emitted collections keyword keeps the
        mapped name - the mappings still rewrite the converted files -
        and the order of the mapped list is respected: a bare name
        whose search order puts ansible.builtin first is not
        recorded."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"
        # the collection of this test is fixed, not derived from the
        # environment of the test run: the mapping renames the legacy
        # name of the collection to it, so it must be different from
        # the legacy name, whatever the environment sets the collection
        # of the other tests to
        test_namespace = "customns"
        test_collection = "customcoll"
        test_prefix = test_namespace + "." + test_collection
        test_prefixdot = test_prefix + "."
        # the legacy name of the collection, which the mapping renames
        # to the collection itself
        legacy = "fedora.linux_system_roles"
        mapping = legacy + ":" + test_prefix

        def convert(role, src, dest, extra_mapping=None):
            cmd = [
                sys.executable,
                str(script),
                "--role",
                role,
                "--new-role",
                role,
                "--src-path",
                str(src),
                "--dest-path",
                str(dest),
                "--namespace",
                test_namespace,
                "--collection",
                test_collection,
                "--subrole-prefix",
                "",
            ]
            if extra_mapping:
                cmd += ["--extra-mapping", extra_mapping]
            return subprocess.run(cmd, capture_output=True, text=True)

        def make_role(top, name, tasks, action_debug=False, module_ping=False):
            role = top / "src" / "linux-system-roles" / name
            (role / "tasks").mkdir(parents=True)
            (role / "tasks" / "main.yml").write_text(tasks)
            if action_debug:
                (role / "action_plugins").mkdir()
                (role / "action_plugins" / "debug.py").write_text("# action debug\n")
            if module_ping:
                (role / "library").mkdir()
                (role / "library" / "ping.py").write_text("# module ping\n")
            return role

        def role_tasks(top, name):
            return (
                top
                / "collections"
                / "ansible_collections"
                / test_namespace
                / test_collection
                / "roles"
                / name
                / "tasks"
                / "main.yml"
            )

        with self.subTest(case="mapped usage recorded"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the collections keyword of the task lists the legacy
                # name of the collection, which the mapping renames to
                # the collection itself: the bare builtin name of the
                # task is recorded, as it would be if the task had
                # named the collection directly
                alpha = make_role(
                    top,
                    "alpha",
                    "- ping:\n" f"  collections: [{legacy}]\n",
                )
                result = convert("alpha", alpha, collections, mapping)
                self.assertEqual(result.returncode, 0, result.stderr)
                state = json.loads(
                    (collections / ".lsr_role2collection_state.json").read_text()
                )
                self.assertEqual(
                    state[test_prefix]["builtin_usage"].get("ping"), ["alpha"]
                )
                # the task keeps the bare name - it is not a conflict
                # while no plugin of the collection has it - and the
                # emitted collections keyword keeps the mapped name
                items = yaml.safe_load(role_tasks(top, "alpha").read_text())
                self.assertEqual(list(items[0]), ["ping", "collections"])
                self.assertEqual(items[0]["collections"], [test_prefix])
                # a later conversion which ships a plugin with the
                # recorded name is rejected - it cannot claim the
                # builtin the earlier role used
                beta = make_role(top, "beta", "- set_fact: {}\n", module_ping=True)
                result = convert("beta", beta, collections)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("one of the plugins must be renamed", result.stderr)
                self.assertIn(
                    "Plugin ping has the name of an Ansible builtin plugin",
                    result.stderr,
                )
                self.assertIn("the tasks of the role(s) alpha", result.stderr)

        with self.subTest(case="mapped conflict qualified"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # a plugin of the collection has the name of the
                # builtin, and the mapped collections of the task
                # search the collection first: the name is qualified
                # with the collection prefix
                beta = make_role(top, "beta", "- set_fact: {}\n", action_debug=True)
                self.assertEqual(convert("beta", beta, collections).returncode, 0)
                gamma = make_role(
                    top,
                    "gamma",
                    "- debug:\n    msg: hello\n" f"  collections: [{legacy}]\n",
                )
                result = convert("gamma", gamma, collections, mapping)
                self.assertEqual(result.returncode, 0, result.stderr)
                items = yaml.safe_load(role_tasks(top, "gamma").read_text())
                self.assertEqual(
                    list(items[0]), [test_prefixdot + "debug", "collections"]
                )
                self.assertEqual(items[0][test_prefixdot + "debug"], {"msg": "hello"})
                self.assertEqual(items[0]["collections"], [test_prefix])

        with self.subTest(case="builtin before mapped collection"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                collections = top / "collections"
                # the mapped list puts ansible.builtin before the
                # collection: the builtin resolves the bare name, so it
                # is not recorded, and a later conversion may ship a
                # plugin with the name
                delta = make_role(
                    top,
                    "delta",
                    "- ping:\n" f"  collections: [ansible.builtin, {legacy}]\n",
                )
                result = convert("delta", delta, collections, mapping)
                self.assertEqual(result.returncode, 0, result.stderr)
                state = json.loads(
                    (collections / ".lsr_role2collection_state.json").read_text()
                )
                self.assertIsNone(state[test_prefix]["builtin_usage"].get("ping"))
                beta = make_role(top, "beta", "- set_fact: {}\n", module_ping=True)
                result = convert("beta", beta, collections)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_plugin_symlinks_symlinked_source_role(self):
        """The plugin links of a role whose source tree entry is a
        symlink to the role checkout - e.g. a source tree of symlinks
        to the role checkouts - are relocated the same way as the links
        of a role at a plain path: the source roots are the paths of
        the links as they were given, so a link target whose '..'
        components were evaluated against the resolved symlinks does
        not match them - the purely lexical target is tried too - see
        _find_source_root.  The compiled bytecode of the Python files -
        a __pycache__ directory, or a .pyc file - is not copied: it is
        a build artifact, not a plugin, and its content differs between
        the roles by construction, so it would collide at the plugin
        destinations shared by the roles of the collection - see
        _is_compiled_bytecode."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            real = top / "src" / "linux-system-roles" / "metrics"
            (real / "tasks").mkdir(parents=True)
            (real / "library").mkdir(parents=True)
            (real / "module_utils").mkdir(parents=True)
            (real / "tests").mkdir(parents=True)
            (real / "tasks" / "main.yml").write_text("- debug: {}\n")
            (real / "library" / "mod.py").write_text("# mod\n")
            (real / "module_utils" / "util0.py").write_text("# util0\n")
            # the compiled bytecode of the role - not copied
            (real / "library" / "__pycache__").mkdir()
            (real / "library" / "__pycache__" / "mod.cpython-314.pyc").write_text(
                "# bytecode\n"
            )
            (real / "library" / "mod.cpython-314.pyc").write_text("# bytecode\n")
            # a test link to the module of the role, and a plugin link
            # into its module_utils
            (real / "tests" / "library").mkdir()
            (real / "tests" / "library" / "mod.py").symlink_to("../../library/mod.py")
            (real / "library" / "link.py").symlink_to("../module_utils/util0.py")
            # the source tree holds the role through a symlink
            work = top / "work"
            work.mkdir()
            (work / "metrics").symlink_to(real)
            result = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--role",
                    "metrics",
                    "--new-role",
                    "metrics",
                    "--src-path",
                    str(work),
                    "--dest-path",
                    str(top / "collections"),
                    "--namespace",
                    namespace,
                    "--collection",
                    collection_name,
                    "--subrole-prefix",
                    "",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            dest = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            # the test link points to the module of the collection
            test_link = dest / "tests" / "metrics" / "library" / "mod.py"
            self.assertTrue(test_link.is_symlink())
            self.assertEqual(os.readlink(test_link), "../../../plugins/modules/mod.py")
            # the plugin link points to the relocated utility
            plugin_link = dest / "plugins" / "modules" / "link.py"
            self.assertTrue(plugin_link.is_symlink())
            self.assertEqual(
                os.readlink(plugin_link), "../module_utils/metrics/util0.py"
            )
            # the compiled bytecode is not shipped
            self.assertFalse((dest / "plugins" / "modules" / "__pycache__").exists())
            self.assertFalse(
                (dest / "plugins" / "modules" / "mod.cpython-314.pyc").exists()
            )

    def test_rewrite_plugin_imports_inline_suite_backslash(self):
        """The split of a root-level from-import in the inline suite of a
        compound statement separates the imports with a semicolon, also
        when the suite is spread over several physical lines by a
        backslash continuation - a newline would break the continuation
        and end the suite - while a genuinely indented import is split
        with a newline and the indent."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main = top / "metrics"
            (main / "library").mkdir(parents=True)
            (main / "module_utils").mkdir(parents=True)
            (main / "tasks").mkdir(parents=True)
            (main / "module_utils" / "util0.py").write_text("UTIL0 = 1\n")
            (main / "library" / "mod.py").write_text(
                "import os\n"
                "\n"
                "\n"
                "def use():\n"
                "    from ansible.module_utils import util0, basic\n"
                "\n"
                "\n"
                "if True: \\\n"
                "    from ansible.module_utils import util0, basic\n"
                "if True: from ansible.module_utils import util0, basic\n"
            )
            (main / "tasks" / "main.yml").write_text("- mod: {}\n")
            result = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--role",
                    "metrics",
                    "--new-role",
                    "metrics",
                    "--src-path",
                    str(main),
                    "--dest-path",
                    str(top / "collections"),
                    "--namespace",
                    namespace,
                    "--collection",
                    collection_name,
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            mod = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
                / "plugins"
                / "modules"
                / "mod.py"
            )
            text = mod.read_text()
            compile(text, str(mod), "exec")
            coll_pkg = (
                "ansible_collections."
                + namespace
                + "."
                + collection_name
                + ".plugins.module_utils.metrics"
            )
            # both inline-suite forms - the backslash-continued one and
            # the same-line one - keep their imports in the suite,
            # separated with a semicolon
            self.assertIn(
                "if True: \\\n"
                "    from "
                + coll_pkg
                + " import util0; from ansible.module_utils import basic",
                text,
            )
            self.assertIn(
                "if True: from "
                + coll_pkg
                + " import util0; from ansible.module_utils import basic",
                text,
            )
            # the genuinely indented import is split with a newline
            self.assertIn(
                "    from " + coll_pkg + " import util0\n"
                "    from ansible.module_utils import basic",
                text,
            )

    def test_rewrite_plugin_imports_import_like_text(self):
        """The plain-import pass matches only the actual import
        statements of the file, at token boundaries - not import-like
        text inside a string literal: the aliased clause of a usage
        example inside a string used to record an alias rewrite, and
        the references of the real code were rewritten to the alias - a
        name which nothing binds, because the import of the string is
        not code.  A real comma-separated import is still rewritten
        clause by clause."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main = top / "metrics"
            (main / "library").mkdir(parents=True)
            (main / "module_utils").mkdir(parents=True)
            (main / "tasks").mkdir(parents=True)
            (main / "module_utils" / "util0.py").write_text("ATTR = 'util0-attr'\n")
            (main / "library" / "mod.py").write_text(
                'USAGE = """\n'
                "import ansible.module_utils.util0 as util\n"
                "print(util.ATTR)\n"
                '"""\n'
                "\n"
                "import os, ansible.module_utils.util0\n"
                "\n"
                "print(ansible.module_utils.util0.ATTR)\n"
            )
            (main / "tasks" / "main.yml").write_text("- mod: {}\n")
            result = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--role",
                    "metrics",
                    "--new-role",
                    "metrics",
                    "--src-path",
                    str(main),
                    "--dest-path",
                    str(top / "collections"),
                    "--namespace",
                    namespace,
                    "--collection",
                    collection_name,
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            collections = top / "collections"
            mod = (
                collections
                / "ansible_collections"
                / namespace
                / collection_name
                / "plugins"
                / "modules"
                / "mod.py"
            )
            text = mod.read_text()
            coll_pkg = (
                "ansible_collections."
                + namespace
                + "."
                + collection_name
                + ".plugins.module_utils.metrics.util0"
            )
            # the real comma-separated import is rewritten clause by
            # clause - the os clause is left unchanged
            self.assertIn("import os, " + coll_pkg + "\n", text)
            # the reference of the real code keeps the qualified
            # collection module path - it is not rewritten to the alias
            # of the import-like text of the string
            self.assertIn("print(" + coll_pkg + ".ATTR)\n", text)
            # the module path inside the string is still rewritten by
            # the reference rewrite - that is intentional
            self.assertIn("import " + coll_pkg + " as util\n", text)
            # the converted plugin runs - the alias of the string binds
            # nothing, and nothing references it
            env = dict(os.environ, PYTHONPATH=str(collections))
            env.pop("PYTHONOPTIMIZE", None)
            run = subprocess.run(
                [sys.executable, str(mod)], capture_output=True, text=True, env=env
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("util0-attr", run.stdout)

    def test_no_ansible_static_sets(self):
        """The converter imports and works without ansible installed:
        the task keywords and the builtin plugin names are static data,
        not derived from an installed ansible."""
        script = textwrap.dedent("""\
            import sys


            class BlockAnsible:
                # simulate an environment without ansible
                def find_spec(self, name, path=None, target=None):
                    if name == "ansible" or name.startswith("ansible."):
                        raise ImportError("No module named %r" % name)


            sys.meta_path.insert(0, BlockAnsible())
            sys.path.insert(0, __REPO__)
            import lsr_role2collection as l2c

            # the task keywords are static: the task attributes are
            # keywords, the play-level keywords and the module names
            # are not
            assert l2c.is_task_keyword("name")
            assert l2c.is_task_keyword("register")
            assert not l2c.is_task_keyword("order")
            assert not l2c.is_task_keyword("mymod")
            # the builtin plugin names are static
            assert l2c._builtin_task_conflicts({"debug", "mymod"}) == {"debug"}
            assert l2c._builtin_task_conflicts({"mymod"}) == set()
            assert l2c._builtin_task_conflicts(set()) == set()
            # a redirect to a builtin plugin is a builtin plugin name too:
            # yum redirects to ansible.builtin.dnf
            assert l2c._builtin_task_conflicts({"yum", "mymod"}) == {"yum"}
            print("NO-ANSIBLE-OK")
            """).replace("__REPO__", repr(str(Path(__file__).resolve().parents[2])))
        # the assertions of the child interpreter must not be optimized
        # away by a PYTHONOPTIMIZE of the parent environment - see
        # run_plugin, which removes it for the same reason
        env = dict(os.environ)
        env.pop("PYTHONOPTIMIZE", None)
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, env=env
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("NO-ANSIBLE-OK", result.stdout)

    def convert_plugin_test_role(self, top, main):
        collections = top / "collections"
        script = Path(inspect.getfile(LSRFileTransformer))
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                "--role",
                "metrics",
                "--new-role",
                "metrics",
                "--src-path",
                str(main),
                "--dest-path",
                str(collections),
                "--namespace",
                namespace,
                "--collection",
                collection_name,
                "--subrole-prefix",
                "",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return collections

    def test_cross_role_plugin_link_uses_target_role_imports(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main, subrole = self.create_plugin_test_tree(top)
            (main / "tasks").mkdir()
            (main / "tasks" / "main.yml").write_text("[]\n")
            for role in (main, subrole):
                (role / "module_utils" / "helper.py").write_text(
                    f"VALUE = {role.name!r}\n"
                )
            target = subrole / "module_utils" / "implementation.py"
            target.write_text(
                "from ansible.module_utils import helper\n"
                "assert helper.VALUE == 'pcp'\n"
            )
            (main / "library" / "linked.py").symlink_to(
                "../roles/pcp/module_utils/implementation.py"
            )
            collections = self.convert_plugin_test_role(top, main)
            plugins = (
                collections
                / "ansible_collections"
                / namespace
                / collection_name
                / "plugins"
            )
            link = plugins / "modules" / "linked.py"
            self.assertTrue(link.is_symlink())
            self.assertEqual(
                link.resolve(), plugins / "module_utils" / "pcp" / target.name
            )
            result = run_plugin(link, collections)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("from ansible.module_utils import helper", target.read_text())

    def test_cross_role_plugin_link_rejected(self):
        """A link of the main role into the library of a sub-role - a
        plugin of another role of the conversion - is an error of the
        role, which the conversion rejects: a plugin is converted as
        the plugin of the role which ships it - its imports are
        rewritten for the module_utils of that role - and the plugin
        directories of the roles of a collection are not shared between
        them, unlike their module_utils, into which a link of another
        role is the supported way to share code - see
        test_cross_role_plugin_link_uses_target_role_imports.  The
        conversion fails during the copy of the plugins - before any
        tasks are written - with a clear message, not with the 'the
        same content rewritten differently' collision which the link
        used to produce, the link is not created, and the plugin of the
        sub-role, which the link pointed at, still converts."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main, subrole = self.create_plugin_test_tree(top)
            (main / "tasks").mkdir()
            (main / "tasks" / "main.yml").write_text("[]\n")
            for role in (main, subrole):
                (role / "module_utils" / "helper.py").write_text(
                    f"VALUE = {role.name!r}\n"
                )
            target = subrole / "library" / "pcp_push.py"
            target.write_text(
                "from ansible.module_utils import helper\n"
                "assert helper.VALUE == 'pcp'\n"
            )
            (main / "library" / "linked.py").symlink_to(
                "../roles/pcp/library/pcp_push.py"
            )
            script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"
            result = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--role",
                    "metrics",
                    "--new-role",
                    "metrics",
                    "--src-path",
                    str(main),
                    "--dest-path",
                    str(top / "collections"),
                    "--namespace",
                    namespace,
                    "--collection",
                    collection_name,
                    "--subrole-prefix",
                    "",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(
                "a role must not link to the plugins of another role", result.stderr
            )
            self.assertIn("linked.py", result.stderr)
            self.assertIn(str(target), result.stderr)
            self.assertNotIn("rewritten differently", result.stderr)
            plugins = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
                / "plugins"
            )
            # the link is not created, and the plugin of the sub-role,
            # which the link pointed at, still converts - with the
            # module_utils of the sub-role
            link = plugins / "modules" / "linked.py"
            self.assertFalse(link.is_symlink())
            self.assertFalse(link.exists())
            target_dest = plugins / "modules" / target.name
            self.assertTrue(target_dest.is_file())
            self.assertIn(f"module_utils.{subrole.name} ", target_dest.read_text())
            # the rejected conversion writes no tasks
            tasks = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
                / "roles"
                / "metrics"
                / "tasks"
                / "main.yml"
            )
            self.assertFalse(tasks.exists())
            self.assertIn("from ansible.module_utils import helper", target.read_text())

    def test_plugin_link_outside_source_roots(self):
        """A plugin of a sub-role which is a link to a file outside the
        plugin directories of the roles of the conversion - e.g. a module
        of the pcp role linked to the plugins directory of its
        repository, which holds the collection layout of the upstream
        repository the role is vendored from, as ansible-pcp does - is
        copied as the real file the link points at: a symlink at the
        destination would point outside the collection, or dangle after
        the conversion, and ansible-test rejects a symlink in the
        plugins directory of a collection - see _resolved_plugin_link.
        The real file is processed like any other plugin of the role -
        its imports are rewritten for the module_utils of the role - and
        it runs with the collection on the import path."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            main, subrole = self.create_plugin_test_tree(top)
            (main / "tasks").mkdir()
            (main / "tasks" / "main.yml").write_text("[]\n")
            (subrole / "tasks").mkdir()
            (subrole / "tasks" / "main.yml").write_text("[]\n")
            (subrole / "module_utils" / "helper.py").write_text("VALUE = 'pcp'\n")
            # the plugins directory of the repository of the sub-role -
            # not one of the legacy plugin directories of the roles, so
            # the target of the link is outside the source plugin roots
            repo = main / "vendor" / "performancecopilot" / "ansible-pcp"
            (repo / "plugins" / "modules").mkdir(parents=True)
            (repo / "plugins" / "modules" / "pcp_push.py").write_text(
                "from ansible.module_utils import helper\n"
                "from ansible.module_utils.basic import AnsibleModule\n"
                "\n"
                "assert helper.VALUE == 'pcp'\n"
                "assert AnsibleModule is not None\n"
            )
            # the module of the sub-role is a link to the plugins
            # directory of its repository
            (subrole / "library" / "pcp_push.py").unlink()
            (subrole / "library" / "pcp_push.py").symlink_to(
                "../../../vendor/performancecopilot/ansible-pcp/"
                "plugins/modules/pcp_push.py"
            )
            collections = self.convert_plugin_test_role(top, main)
            plugins = (
                collections
                / "ansible_collections"
                / namespace
                / collection_name
                / "plugins"
            )
            push = plugins / "modules" / "pcp_push.py"
            # the link is copied as the real file it points at
            self.assertFalse(push.is_symlink())
            self.assertTrue(push.is_file())
            # the collection holds no symlink in its plugins directory
            for dirpath, dirnames, filenames in os.walk(plugins):
                for name in dirnames + filenames:
                    self.assertFalse((Path(dirpath) / name).is_symlink(), name)
            # the imports of the real file are rewritten for the
            # module_utils of the sub-role
            self.assertIn(
                f"from ansible_collections.{namespace}.{collection_name}"
                ".plugins.module_utils.pcp import helper",
                push.read_text(),
            )
            # the materialized module runs with the collection on the
            # import path
            result = run_plugin(push, collections)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_task_cb_action_keys_only(self):
        """The FQCN qualification of the task action keys does not rename
        the task keywords or labels: a sub-role module named `name` (or
        `when`, `with_items`, ...) must not rename the `name:` label of a
        task, while an ordinary module call such as `pcp_push` remains
        eligible for the qualification."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            tasks_path = top / "tasks" / "main.yml"
            tasks_path.parent.mkdir(parents=True)
            tasks_path.write_text(
                "- name: push data\n"
                "  vars:\n"
                "    myvar: hello\n"
                '  when: myvar == "hello"\n'
                "  with_items:\n"
                "    - one\n"
                "  register: result\n"
                "  pcp_push:\n"
                '    arg: "{{ item }}"\n'
                "- name: another task\n"
                "  debug:\n"
                '    msg: "{{ myvar }}"\n'
                "- order: {}\n"
                "- action: register\n"
            )
            transformer_args = {
                "namespace": namespace,
                "collection": collection_name,
                "prefix": prefixdot,
                "subrole_prefix": "",
                "replace_dot": "_",
                # the role_modules hold the module inventory against
                # which the tasks are qualified - for the tasks of a
                # sub-role, as returned by get_fqcn_role_modules, which
                # includes the keyword-named modules - to check that the
                # task_cb guard excludes them from the direct-key
                # qualification
                "role_modules": {
                    "name",
                    "when",
                    "vars",
                    "with_items",
                    "pcp_push",
                    "order",
                    "register",
                },
                "src_owner": "linux-system-roles",
                "top_dir": dest_path,
                "extra_mapping_src_owner": [],
                "extra_mapping_src_role": [],
                "extra_mapping_dest_prefix": [],
                "extra_mapping_dest_role": [],
            }
            lsrft = LSRFileTransformer(
                str(tasks_path), "metrics", "metrics", transformer_args
            )
            lsrft.run()
            lsrft.outputfile = str(tasks_path)
            lsrft.write()
            self.assertEqual(
                tasks_path.read_text(),
                "- name: push data\n"
                "  vars:\n"
                "    myvar: hello\n"
                '  when: myvar == "hello"\n'
                "  with_items:\n"
                "    - one\n"
                "  register: result\n"
                "  " + prefix + ".pcp_push:\n"
                '    arg: "{{ item }}"\n'
                "- name: another task\n"
                "  debug:\n"
                '    msg: "{{ myvar }}"\n'
                "- " + prefixdot + "order: {}\n"
                "- action: " + prefixdot + "register\n",
            )

    def test_task_cb_action_local_action(self):
        """The FQCN qualification of the task action keys also qualifies
        the module name referenced in the value of the `action` and
        `local_action` task keywords - in the forms supported by Ansible
        - preserving the keyword and all the arguments: only the module
        name, the first word of the value, or of the value of its
        `module` entry for the dict form, is rewritten.  A module which
        is not a module of the role or of its sub-roles is not
        qualified, and neither is a value whose first word is a
        template.  A module whose name is an Ansible task keyword - e.g.
        a sub-role module named `name` - is qualified through the value
        of `action` or `local_action` - the first word of the value is
        the module reference, not a task key - while the `name:` label
        of the tasks is not renamed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            tasks_path = top / "tasks" / "main.yml"
            tasks_path.parent.mkdir(parents=True)
            tasks_path.write_text(
                "- name: direct module key\n"
                "  pcp_push:\n"
                "    arg: value\n"
                "- name: action keyword\n"
                "  action: pcp_push src=a dest=b\n"
                "- name: local_action keyword\n"
                "  local_action: pcp_push src=a dest=b\n"
                "- name: action keyword, dict form\n"
                "  action:\n"
                "    module: pcp_push\n"
                "    src: a\n"
                "- name: local_action keyword, dict form\n"
                "  local_action:\n"
                "    module: pcp_push\n"
                "    src: a\n"
                "- name: module with arguments in the module entry\n"
                "  action:\n"
                "    module: pcp_push src=a\n"
                "    dest: b\n"
                "- name: keyword-named module via action - qualified\n"
                "  action: name src=a\n"
                "- name: keyword-named module via local_action dict - qualified\n"
                "  local_action:\n"
                "    module: name\n"
                "    src: a\n"
                "- name: external module - not qualified\n"
                "  action: command echo hi\n"
                "- name: template first word - not qualified\n"
                '  action: "{{ modname }} arg"\n'
            )
            transformer_args = {
                "namespace": namespace,
                "collection": collection_name,
                "prefix": prefixdot,
                "subrole_prefix": "",
                "replace_dot": "_",
                "role_modules": {"pcp_push", "name"},
                "src_owner": "linux-system-roles",
                "top_dir": dest_path,
                "extra_mapping_src_owner": [],
                "extra_mapping_src_role": [],
                "extra_mapping_dest_prefix": [],
                "extra_mapping_dest_role": [],
            }
            lsrft = LSRFileTransformer(
                str(tasks_path), "metrics", "metrics", transformer_args
            )
            lsrft.run()
            lsrft.outputfile = str(tasks_path)
            lsrft.write()
            self.assertEqual(
                tasks_path.read_text(),
                "- name: direct module key\n"
                "  " + prefix + ".pcp_push:\n"
                "    arg: value\n"
                "- name: action keyword\n"
                "  action: " + prefix + ".pcp_push src=a dest=b\n"
                "- name: local_action keyword\n"
                "  local_action: " + prefix + ".pcp_push src=a dest=b\n"
                "- name: action keyword, dict form\n"
                "  action:\n"
                "    module: " + prefix + ".pcp_push\n"
                "    src: a\n"
                "- name: local_action keyword, dict form\n"
                "  local_action:\n"
                "    module: " + prefix + ".pcp_push\n"
                "    src: a\n"
                "- name: module with arguments in the module entry\n"
                "  action:\n"
                "    module: " + prefix + ".pcp_push src=a\n"
                "    dest: b\n"
                "- name: keyword-named module via action - qualified\n"
                "  action: " + prefix + ".name src=a\n"
                "- name: keyword-named module via local_action dict - qualified\n"
                "  local_action:\n"
                "    module: " + prefix + ".name\n"
                "    src: a\n"
                "- name: external module - not qualified\n"
                "  action: command echo hi\n"
                "- name: template first word - not qualified\n"
                '  action: "{{ modname }} arg"\n',
            )

    def test_task_cb_action_anchor_shared(self):
        """Two tasks may share the value of their `action` or
        `local_action` keyword through a YAML anchor and its alias.
        The dict form of the module reference was rewritten by mutating
        the shared mapping: the qualification of one task - which its
        own `collections` keyword may make different from the one of
        the other task sharing the value - changed the module reference
        of the other task too, and the last task processed decided the
        module name of all of them.  The mapping of the task which is
        qualified is copied, so that every task keeps its own module
        reference, and the keyword and all the arguments are preserved
        as they are."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            tasks_path = top / "tasks" / "main.yml"
            tasks_path.parent.mkdir(parents=True)
            tasks_path.write_text(
                "- name: first task\n"
                "  action: &shared\n"
                "    module: debug\n"
                "    msg: first\n"
                "- name: second task\n"
                "  collections:\n"
                "    - " + prefix + "\n"
                "  action: *shared\n"
            )
            transformer_args = {
                "namespace": namespace,
                "collection": collection_name,
                "prefix": prefixdot,
                "subrole_prefix": "",
                "replace_dot": "_",
                # debug is the name of a plugin of the collection, not
                # of this role - see builtin_conflicts
                "role_modules": set(),
                "builtin_conflicts": {"debug"},
                "src_owner": "linux-system-roles",
                "top_dir": dest_path,
                "extra_mapping_src_owner": [],
                "extra_mapping_src_role": [],
                "extra_mapping_dest_prefix": [],
                "extra_mapping_dest_role": [],
            }
            lsrft = LSRFileTransformer(
                str(tasks_path), "metrics", "metrics", transformer_args
            )
            lsrft.run()
            lsrft.outputfile = str(tasks_path)
            lsrft.write()
            # the first task resolves the module as the builtin, the
            # second one - which searches the collection first - as the
            # plugin of the collection: the shared value no longer
            # couples their qualifications
            self.assertEqual(
                tasks_path.read_text(),
                "- name: first task\n"
                "  action:\n"
                "    module: ansible.builtin.debug\n"
                "    msg: first\n"
                "- name: second task\n"
                "  collections:\n"
                "    - " + prefix + "\n"
                "  action:\n"
                "    module: " + prefix + ".debug\n"
                "    msg: first\n",
            )

    def create_plugin_test_tree(self, top):
        """Create a role with plugins, and a sub-role with plugins, in top.
        Returns (role path, sub-role path)."""
        role_path = top / "src" / "linux-system-roles" / "metrics"
        subrole_path = role_path / "roles" / "pcp"
        # main role plugins
        library = role_path / "library"
        library.mkdir(parents=True)
        (library / "mainmod.py").write_text("# mainmod\n")
        module_utils = role_path / "module_utils"
        module_utils.mkdir()
        (module_utils / "mainutil.py").write_text("# mainutil\n")
        (module_utils / "maindir").mkdir()
        (module_utils / "maindir" / "x.py").write_text("# x\n")
        filter_plugins = role_path / "filter_plugins"
        filter_plugins.mkdir()
        (filter_plugins / "mainfilter.py").write_text("# mainfilter\n")
        # sub-role plugins
        library = subrole_path / "library"
        library.mkdir(parents=True)
        (library / "pcp_push.py").write_text("# pcp_push\n")
        module_utils = subrole_path / "module_utils"
        module_utils.mkdir()
        (module_utils / "subutil.py").write_text("# subutil\n")
        test_plugins = subrole_path / "test_plugins"
        test_plugins.mkdir()
        (test_plugins / "subtest.py").write_text("# subtest\n")
        return role_path, subrole_path

    @staticmethod
    def convert_plugins(src, dest, new_role, copied_plugins, shared_content):
        """Convert the plugins of the role at src to the collection at
        dest, like role2collection does, with the dict in which the
        original content of the plugins shared by several roles is
        recorded.  The recording is done by the import rewriting - see
        rewrite_plugin_imports - but it used to be done by the copy of
        the plugins, which read each plugin file shared with another
        role of the conversion - a plugin which is a symlink to a
        sub-directory cannot be read as a file; shared_content is still
        passed to the copy while it accepts it, so that the tests which
        use this helper fail, with the error the copy raised for such a
        symlink, if the recording - and the reading of the plugin files
        - ever moves back into the copy path."""
        args = [src, dest, new_role, copied_plugins]
        if "shared_content" in inspect.signature(convert_role_plugins).parameters:
            # the copy used to record the content - pass the dict to it
            # while it still accepts it
            args.append(shared_content)
        return convert_role_plugins(*args)

    def test_convert_role_plugins(self):
        """Convert the plugins of a role and of a sub-role to top-level
        collection plugins."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            plugins_dir = dest_base_dir / "plugins"
            copied_plugins = {}
            main_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )

            self.assertEqual(
                sorted(str(p.relative_to(plugins_dir)) for p in main_files),
                [
                    "filter/mainfilter.py",
                    "module_utils/maindir/x.py",
                    "module_utils/metrics/mainutil.py",
                    "modules/mainmod.py",
                ],
            )
            self.assertEqual(
                sorted(str(p.relative_to(plugins_dir)) for p in sub_files),
                [
                    "module_utils/private_metrics_subrole_pcp/subutil.py",
                    "modules/pcp_push.py",
                    "test/subtest.py",
                ],
            )
            for relpath in (
                "filter/mainfilter.py",
                "module_utils/maindir/x.py",
                "module_utils/metrics/mainutil.py",
                "modules/mainmod.py",
                "module_utils/private_metrics_subrole_pcp/subutil.py",
                "modules/pcp_push.py",
                "test/subtest.py",
            ):
                self.assertTrue((plugins_dir / relpath).is_file(), f"missing {relpath}")

    def test_convert_role_plugins_collision(self):
        """Plugins with the same name but different content, from different
        roles, cause a warning, and the first one copied is kept.  Plugins
        with the same name and the same content at the same shared package
        destination are not a collision: the identical-content branch of
        _copy_plugin_file is taken, with no warning, and both conversions
        return the destination."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            other_subrole_path = role_path / "roles" / "other"
            # same name as the sub-role plugin, different content
            library = other_subrole_path / "library"
            library.mkdir(parents=True)
            (library / "pcp_push.py").write_text("# other version\n")
            # the same name and content as the sub-role module_utils - both
            # roles provide an identical subutil.py in a module_utils
            # sub-directory, which both copy to the same shared package
            # destination plugins/module_utils/subpkg
            for sr_path in (subrole_path, other_subrole_path):
                subpkg = sr_path / "module_utils" / "subpkg"
                subpkg.mkdir(parents=True)
                (subpkg / "subutil.py").write_text("# subutil\n")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            copied_plugins = {}
            convert_role_plugins(role_path, dest_base_dir, "metrics", copied_plugins)
            sub_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            with self.assertLogs(level="ERROR") as cm:
                other_files = convert_role_plugins(
                    other_subrole_path,
                    dest_base_dir,
                    "private_metrics_subrole_other",
                    copied_plugins,
                )
            self.assertTrue(
                any("pcp_push.py" in msg and "skipping" in msg for msg in cm.output),
                cm.output,
            )
            # the sub-role version is kept
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "pcp_push.py").read_text(),
                "# pcp_push\n",
            )
            # both conversions return the shared package destination of
            # the identical utility file, and the sub-role version is kept
            subutil_dest = (
                dest_base_dir / "plugins" / "module_utils" / "subpkg" / "subutil.py"
            )
            self.assertIn(subutil_dest, sub_files)
            self.assertIn(subutil_dest, other_files)
            self.assertEqual(subutil_dest.read_text(), "# subutil\n")
            # the identical module_utils file is not a collision
            self.assertFalse(any("subutil" in msg for msg in cm.output), cm.output)

    def test_convert_role_plugins_symlinks(self):
        """The symlinks to the utility files remain valid after the
        relocation of the utility files to plugins/module_utils/ROLE: the
        link to a utility file and its target are both kept under ROLE, or
        the link target is rewritten to the relocated file.  A symlink whose
        target cannot be relocated is copied as is, and is skipped, with a
        warning, instead of crashing, by rewrite_plugin_imports."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            module_utils = role_path / "module_utils"
            module_utils.mkdir(parents=True)
            (module_utils / "util0.py").write_text("# util0\n")
            # a symlink to a sibling utility file - both the link and its
            # target are kept under ROLE
            (module_utils / "util1.py").symlink_to("util0.py")
            # a sub-directory
            subdir = module_utils / "subdir"
            subdir.mkdir()
            (subdir / "x.py").write_text("# x\n")
            # a symlink in the sub-directory to a utility file directly in
            # module_utils - the link target is rewritten to the relocated
            # file
            (subdir / "y.py").symlink_to("../util0.py")
            # a symlink to a file in the sub-directory - the link is kept
            # under ROLE, and the link target is rewritten
            (module_utils / "util2.py").symlink_to("subdir/x.py")
            # a symlink to a sub-directory - copied as a symlink to the
            # sub-directory
            (module_utils / "linkdir").symlink_to("subdir")
            # a .py-named symlink to a sub-directory - not a Python file:
            # skipped by the import rewriting, which would otherwise fail
            # to read it
            (module_utils / "linkpkg.py").symlink_to("subdir")
            # a symlink whose target cannot be relocated - copied as is
            (module_utils / "util3.py").symlink_to("../files/nope.py")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"

            # the utility file and the link to it are both under ROLE, and
            # the link is not dangling
            util1 = module_utils_dir / "metrics" / "util1.py"
            self.assertTrue((module_utils_dir / "metrics" / "util0.py").is_file())
            self.assertTrue(util1.is_symlink())
            self.assertTrue(util1.exists())
            self.assertEqual(os.readlink(util1), "util0.py")

            # the sub-directory is copied as it is
            self.assertTrue((module_utils_dir / "subdir" / "x.py").is_file())

            # the link in the sub-directory points to the relocated file
            y = module_utils_dir / "subdir" / "y.py"
            self.assertTrue(y.is_symlink())
            self.assertTrue(y.exists())
            self.assertEqual(
                os.readlink(y),
                os.path.relpath(
                    module_utils_dir / "metrics" / "util0.py",
                    module_utils_dir / "subdir",
                ),
            )

            # the link to the file of the sub-directory is under ROLE, with
            # the target rewritten
            util2 = module_utils_dir / "metrics" / "util2.py"
            self.assertTrue(util2.is_symlink())
            self.assertTrue(util2.exists())
            self.assertEqual(
                os.readlink(util2),
                os.path.relpath(
                    module_utils_dir / "subdir" / "x.py", module_utils_dir / "metrics"
                ),
            )

            # the link to the sub-directory
            linkdir = module_utils_dir / "linkdir"
            self.assertTrue(linkdir.is_symlink())
            self.assertTrue(linkdir.exists())
            self.assertEqual(os.readlink(linkdir), "subdir")

            # the .py-named link to the sub-directory is copied as a
            # symlink to the relocated sub-directory, and is skipped by
            # the import rewriting below, which does not read it - a
            # symlink which resolves to a directory is not a Python file
            linkpkg = module_utils_dir / "linkpkg.py"
            self.assertTrue(linkpkg.is_symlink())
            self.assertTrue(linkpkg.exists())
            self.assertEqual(os.readlink(linkpkg), "subdir")

            # the link whose target cannot be relocated is copied as is, and
            # dangles - rewrite_plugin_imports skips it without crashing
            util3 = module_utils_dir / "metrics" / "util3.py"
            self.assertTrue(util3.is_symlink())
            self.assertFalse(util3.exists())
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            with self.assertLogs(level="WARNING") as cm:
                rewrite_plugin_imports(plugin_files, role_path, "metrics")
            self.assertTrue(
                any(
                    "dangling plugin symlink" in msg and "util3.py" in msg
                    for msg in cm.output
                ),
                cm.output,
            )

    def test_convert_role_plugins_stale(self):
        """A plugin left over from a previous conversion of the collection,
        with a different content, is overwritten.  A stale symlink at the
        destination is removed before the copy, so that it is not followed
        by the copy of a regular file (which would corrupt the file it
        points to), and so that the copy of a symlink does not fail with
        FileExistsError."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # a module which is a symlink whose target cannot be relocated
            # to the collection - it is copied as is
            (role_path / "library" / "linkmod.py").symlink_to("../files/nope.py")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            modules_dir = dest_base_dir / "plugins" / "modules"
            modules_dir.mkdir(parents=True)
            # a stale file from a previous conversion
            (modules_dir / "pcp_push.py").write_text("# stale version\n")
            # stale symlinks from a previous conversion
            victim = top / "victim.py"
            victim.write_text("# victim\n")
            (modules_dir / "mainmod.py").symlink_to(
                os.path.relpath(victim, modules_dir)
            )
            (modules_dir / "linkmod.py").symlink_to("nope.py")
            copied_plugins = {}
            convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            self.assertEqual((modules_dir / "pcp_push.py").read_text(), "# pcp_push\n")
            convert_role_plugins(
                role_path,
                dest_base_dir,
                "metrics",
                copied_plugins,
            )
            # the stale symlink is replaced by a regular file copy, and the
            # file it pointed to is not modified - the copy must not follow
            # the stale symlink
            mainmod = modules_dir / "mainmod.py"
            self.assertFalse(mainmod.is_symlink())
            self.assertEqual(mainmod.read_text(), "# mainmod\n")
            self.assertEqual(victim.read_text(), "# victim\n")
            # the stale symlink is replaced by the copy of the symlink -
            # copying a symlink over an existing file fails with
            # FileExistsError
            linkmod = modules_dir / "linkmod.py"
            self.assertTrue(linkmod.is_symlink())
            self.assertEqual(os.readlink(linkmod), "../files/nope.py")

    def test_convert_role_plugins_symlink_into_source(self):
        """A symlink left over from a previous conversion of the
        collection, which points into the source checkout, is not kept
        as an already present plugin, even though it points to the same
        file as the source symlink: the already present shortcut applies
        only to a dest symlink which already points to the relocated
        collection target, so the link proceeds through the relocation -
        otherwise the collection would hold a link into the source
        checkout, which the import rewriting does not necessarily
        replace, as it writes a plugin file only when its content
        changes - see _write_plugin_bytes."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            library = role_path / "library"
            module_utils = role_path / "module_utils"
            library.mkdir(parents=True)
            module_utils.mkdir()
            # the utility file holds no ansible.module_utils imports - no
            # import edits are needed, so nothing else would replace a
            # link into the source checkout at the destination
            (module_utils / "util0.py").write_text("# util0\n")
            # a library module symlinked to the utility file - its target
            # is inside the module_utils dir, so the link target is
            # relocated
            (library / "mod.py").symlink_to("../module_utils/util0.py")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            modules_dir = dest_base_dir / "plugins" / "modules"
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            # leftovers from a previous conversion of this collection,
            # run by a version which copied the symlinks with their
            # original targets: the utility file was copied, and the
            # module link points into the source checkout
            (module_utils_dir / "metrics").mkdir(parents=True)
            modules_dir.mkdir(parents=True)
            (module_utils_dir / "metrics" / "util0.py").write_text("# util0\n")
            (modules_dir / "mod.py").symlink_to(
                os.path.relpath(module_utils / "util0.py", modules_dir)
            )
            copied_plugins = {}
            convert_role_plugins(role_path, dest_base_dir, "metrics", copied_plugins)
            # the module link points to the relocated utility file of the
            # collection, and resolves inside the collection - not into
            # the source checkout
            mod = modules_dir / "mod.py"
            self.assertTrue(mod.is_symlink())
            self.assertTrue(mod.exists())
            self.assertEqual(
                os.readlink(mod),
                os.path.relpath(module_utils_dir / "metrics" / "util0.py", modules_dir),
            )
            self.assertEqual(
                Path(os.path.realpath(mod)),
                module_utils_dir / "metrics" / "util0.py",
            )

    def test_convert_role_plugins_symlink_dots_after_symlink(self):
        """A '..' in a link target which follows a symlink component
        applies to the directory the symlink resolves to, not to the
        directory which holds the link: the link is relocated to the
        collection copy of the file the target resolves to, while a link
        with no '..' after a symlink keeps its lexical path - see
        _abspath_dots_after_symlinks."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            library = role_path / "library"
            module_utils = role_path / "module_utils"
            library.mkdir(parents=True)
            (module_utils / "deep" / "d1").mkdir(parents=True)
            (module_utils / "deep" / "d1" / "marker.py").write_text("# marker\n")
            (module_utils / "deep" / "util0.py").write_text("# deep util0\n")
            (module_utils / "util0.py").write_text("# flat util0\n")
            (module_utils / "lnk").symlink_to("deep/d1")
            # the '..' after the symlink lnk applies to deep/d1, so the
            # target resolves to module_utils/deep/util0.py, not to the
            # lexical module_utils/util0.py
            (library / "mod.py").symlink_to("../module_utils/lnk/../util0.py")
            # an ordinary link - no '..' after a symlink - keeps its
            # lexical path: it is an alias of the copied flat utility of
            # the role
            (library / "alias.py").symlink_to("../module_utils/util0.py")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            modules_dir = dest_base_dir / "plugins" / "modules"
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            convert_role_plugins(role_path, dest_base_dir, "metrics", copied_plugins)
            mod = modules_dir / "mod.py"
            self.assertTrue(mod.is_symlink())
            self.assertEqual(
                os.readlink(mod),
                os.path.relpath(module_utils_dir / "deep" / "util0.py", modules_dir),
            )
            self.assertEqual(
                Path(os.path.realpath(mod)),
                module_utils_dir / "deep" / "util0.py",
            )
            alias = modules_dir / "alias.py"
            self.assertTrue(alias.is_symlink())
            self.assertEqual(
                os.readlink(alias),
                os.path.relpath(module_utils_dir / "metrics" / "util0.py", modules_dir),
            )

    def test_convert_role_plugins_symlink_idempotent(self):
        """A re-conversion of a role over an existing collection keeps
        an already correct relocated plugin symlink through the
        already-present shortcut: the dest link is compared with the
        planned relocated target directly, because it resolves to the
        copy of the target inside the collection, not to the source
        file which the src link resolves to, so a comparison through
        the files they resolve to never matches - without the direct
        comparison the shortcut does not fire for a relocated symlink,
        and the conversion needlessly unlinks and re-creates the link -
        see _copy_plugin_file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            library = role_path / "library"
            module_utils = role_path / "module_utils"
            library.mkdir(parents=True)
            module_utils.mkdir()
            # the utility file holds no ansible.module_utils imports - no
            # import edits change the plugin content
            (module_utils / "util0.py").write_text("# util0\n")
            # a library module symlinked to the utility file - its target
            # is inside the module_utils dir, so the link target is
            # relocated
            (library / "mod.py").symlink_to("../module_utils/util0.py")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            modules_dir = dest_base_dir / "plugins" / "modules"
            copied_plugins = {}
            convert_role_plugins(role_path, dest_base_dir, "metrics", copied_plugins)
            mod = modules_dir / "mod.py"
            self.assertTrue(mod.is_symlink())
            link_target = os.readlink(mod)
            inode = mod.lstat().st_ino
            # a re-conversion of the same role over the existing
            # collection, with a fresh copied_plugins dict, as in a new
            # conversion process - the already correct relocated link is
            # kept through the already-present shortcut, not unlinked
            # and re-created: its inode is unchanged, and the shortcut
            # reports the plugin as already present
            with self.assertLogs(level="DEBUG") as cm:
                convert_role_plugins(role_path, dest_base_dir, "metrics", {})
            self.assertTrue(
                any(f"is already present at {mod}" in msg for msg in cm.output),
                cm.output,
            )
            self.assertEqual(mod.lstat().st_ino, inode)
            self.assertEqual(os.readlink(mod), link_target)

    def test_convert_role_plugins_dest_entry_types(self):
        """The type and the ownership of an existing entry at a
        destination path are checked before a plugin directory is
        descended into, or a plugin file is copied over it: two real
        directories are merged; a file or a symlink where a directory is
        needed, or a directory where a file is needed, is replaced only
        if it is left over from a previous conversion of the collection
        - an entry copied from another role of this conversion is a
        collision, which is reported, while the existing entry is kept;
        the copy does not descend into a symlink, which could modify a
        file outside the collection."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            library = role_path / "library"
            sublibrary = subrole_path / "library"
            # merge: both roles have a directory with the same name
            for path, name, text in (
                (library, "mainmod.py", "# main\n"),
                (sublibrary, "submod.py", "# sub\n"),
            ):
                (path / "common").mkdir()
                (path / "common" / name).write_text(text)
            # the main role has a file where the sub-role has a directory
            (library / "taken").write_text("# main file\n")
            (sublibrary / "taken").mkdir()
            (sublibrary / "taken" / "inner.py").write_text("# inner\n")
            # the main role has a directory where the sub-role has a file
            (library / "holder").mkdir()
            (library / "holder" / "inner.py").write_text("# main inner\n")
            (sublibrary / "holder").write_text("# sub file\n")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            modules_dir = dest_base_dir / "plugins" / "modules"
            # stale entries left over from a previous conversion of the
            # collection: a file, a directory, and a symlink to a
            # directory outside the collection
            modules_dir.mkdir(parents=True)
            (modules_dir / "stale_file").write_text("# stale\n")
            (modules_dir / "stale_dir").mkdir()
            (modules_dir / "stale_dir" / "junk.py").write_text("# junk\n")
            outside = top / "outside"
            outside.mkdir()
            (outside / "victim.py").write_text("# victim\n")
            (modules_dir / "stale_link").symlink_to(
                os.path.relpath(outside, modules_dir), target_is_directory=True
            )
            # the role has a directory for each stale entry
            for name in ("stale_file", "stale_link"):
                (library / name).mkdir()
                (library / name / "inner.py").write_text("# inner\n")
            # ... and a file where the stale directory is
            (library / "stale_dir").write_text("# fresh file\n")
            copied_plugins = {}
            convert_role_plugins(role_path, dest_base_dir, "metrics", copied_plugins)
            with self.assertLogs(level="ERROR") as cm:
                convert_role_plugins(
                    subrole_path,
                    dest_base_dir,
                    "private_metrics_subrole_pcp",
                    copied_plugins,
                )
            # the collisions of the sub-role with the main role are
            # reported, and nothing else
            self.assertEqual(len(cm.output), 2, cm.output)
            self.assertTrue(
                any(
                    "is a directory, not a file" in msg and "taken" in msg
                    for msg in cm.output
                ),
                cm.output,
            )
            self.assertTrue(
                any(
                    "is a file, not a directory" in msg and "holder" in msg
                    for msg in cm.output
                ),
                cm.output,
            )
            # the directories of the two roles are merged
            self.assertEqual(
                (modules_dir / "common" / "mainmod.py").read_text(), "# main\n"
            )
            self.assertEqual(
                (modules_dir / "common" / "submod.py").read_text(), "# sub\n"
            )
            # the entries of the main role are kept
            self.assertTrue((modules_dir / "taken").is_file())
            self.assertEqual((modules_dir / "taken").read_text(), "# main file\n")
            self.assertEqual(
                (modules_dir / "holder" / "inner.py").read_text(), "# main inner\n"
            )
            # the stale entries are replaced
            self.assertEqual(
                (modules_dir / "stale_file" / "inner.py").read_text(), "# inner\n"
            )
            self.assertTrue((modules_dir / "stale_dir").is_file())
            self.assertEqual((modules_dir / "stale_dir").read_text(), "# fresh file\n")
            # the stale symlink is replaced with a real directory - the
            # copy does not write through it
            self.assertTrue((modules_dir / "stale_link").is_dir())
            self.assertFalse((modules_dir / "stale_link").is_symlink())
            self.assertEqual(
                (modules_dir / "stale_link" / "inner.py").read_text(), "# inner\n"
            )
            self.assertEqual((outside / "victim.py").read_text(), "# victim\n")
            self.assertEqual(sorted(p.name for p in outside.iterdir()), ["victim.py"])

    def test_convert_role_plugins_role_utils_dir_entry(self):
        """The directory-entry collision policy is applied to the
        role-specific directory plugins/module_utils/ROLE before its
        children - the utility files directly in the module_utils dir
        of the role - are copied into it: a real directory at the path
        is merged with them, while a file or a symlink at the path is
        replaced only if it is left over from a previous conversion of
        the collection - an entry copied from another role of this
        conversion, such as the copy of a symlink to a sub-directory of
        its module_utils whose name is the same as the name of this
        role, is a collision, which is reported, while the existing
        entry is kept and the utility files of the role are skipped: a
        symlink at the path must not redirect the copy of the children,
        which would write outside the collection or into the files of
        another role, while the ownership of the path, not of the file,
        is recorded."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the main role has a symlink to its maindir sub-directory,
            # named as the collection name of the sub-role: its copy at
            # plugins/module_utils/private_metrics_subrole_pcp occupies
            # the place of the role-specific directory of the sub-role
            (role_path / "module_utils" / "private_metrics_subrole_pcp").symlink_to(
                "maindir"
            )
            # a role with a sub-directory named as the collection name
            # of another role - a shared sub-directory, which ends up as
            # a real directory at the role-specific path of that role
            shared_role_path = top / "src" / "linux-system-roles" / "shared"
            (shared_role_path / "module_utils" / "consumer").mkdir(parents=True)
            (
                shared_role_path / "module_utils" / "consumer" / "sharedutil.py"
            ).write_text("# sharedutil\n")
            # a role whose flat utility file lands in the real directory
            # of shared - the two are merged
            consumer_role_path = top / "src" / "linux-system-roles" / "consumer"
            (consumer_role_path / "module_utils").mkdir(parents=True)
            (consumer_role_path / "module_utils" / "util0.py").write_text(
                "# consumer util0\n"
            )
            # a role whose role-specific path is pre-seeded with a
            # regular file left over from a previous conversion of the
            # collection
            file_role_path = top / "src" / "linux-system-roles" / "fileleft"
            (file_role_path / "module_utils").mkdir(parents=True)
            (file_role_path / "module_utils" / "util1.py").write_text(
                "# fileleft util1\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            module_utils_dir.mkdir(parents=True)
            # leftovers from a previous conversion of the collection at
            # the role-specific paths: a symlink to a directory outside
            # the collection, and a regular file
            outside = top / "outside"
            outside.mkdir()
            (outside / "victim.py").write_text("# victim\n")
            (module_utils_dir / "metrics").symlink_to(
                os.path.relpath(outside, module_utils_dir), target_is_directory=True
            )
            (module_utils_dir / "fileleft").write_text("# stale\n")
            copied_plugins = {}
            # the leftover symlink at the role-specific path of the main
            # role is replaced with a real directory: its utility file
            # is copied inside the collection, and nothing is written
            # through the link, outside the collection
            convert_role_plugins(role_path, dest_base_dir, "metrics", copied_plugins)
            self.assertTrue((module_utils_dir / "metrics").is_dir())
            self.assertFalse((module_utils_dir / "metrics").is_symlink())
            self.assertEqual(
                (module_utils_dir / "metrics" / "mainutil.py").read_text(),
                "# mainutil\n",
            )
            self.assertEqual((outside / "victim.py").read_text(), "# victim\n")
            self.assertEqual(sorted(p.name for p in outside.iterdir()), ["victim.py"])
            # the real directory of shared at the role-specific path of
            # consumer is merged with the flat utility file of consumer
            convert_role_plugins(
                shared_role_path, dest_base_dir, "shared", copied_plugins
            )
            convert_role_plugins(
                consumer_role_path, dest_base_dir, "consumer", copied_plugins
            )
            self.assertEqual(
                (module_utils_dir / "consumer" / "sharedutil.py").read_text(),
                "# sharedutil\n",
            )
            self.assertEqual(
                (module_utils_dir / "consumer" / "util0.py").read_text(),
                "# consumer util0\n",
            )
            # the leftover regular file at the role-specific path of
            # fileleft is replaced with a real directory
            convert_role_plugins(
                file_role_path, dest_base_dir, "fileleft", copied_plugins
            )
            self.assertTrue((module_utils_dir / "fileleft").is_dir())
            self.assertEqual(
                (module_utils_dir / "fileleft" / "util1.py").read_text(),
                "# fileleft util1\n",
            )
            # the symlink copied from the main role occupies the
            # role-specific path of the sub-role: its utility file is
            # not written through the link - no file is created in its
            # target maindir, and no ownership is recorded for a path
            # under the link - the collision is reported, and the
            # symlink of the main role is kept
            with self.assertLogs(level="ERROR") as cm:
                convert_role_plugins(
                    subrole_path,
                    dest_base_dir,
                    "private_metrics_subrole_pcp",
                    copied_plugins,
                )
            self.assertEqual(len(cm.output), 1, cm.output)
            self.assertIn("is a directory, not a file", cm.output[0])
            self.assertIn("private_metrics_subrole_pcp", cm.output[0])
            self.assertTrue(
                (module_utils_dir / "private_metrics_subrole_pcp").is_symlink()
            )
            self.assertFalse((module_utils_dir / "maindir" / "subutil.py").exists())
            self.assertNotIn(
                module_utils_dir / "private_metrics_subrole_pcp" / "subutil.py",
                copied_plugins,
            )
            # the files of the maindir sub-directory of the main role are
            # kept as they were
            self.assertEqual(
                (module_utils_dir / "maindir" / "x.py").read_text(), "# x\n"
            )

    def test_convert_role_plugins_shared_dir_symlink(self):
        """A plugin which is a symlink to a sub-directory of the
        module_utils of a role, shared with another role of the
        conversion - both roles have a sub-directory with the same name
        and content, and a .py-named symlink to it - is copied as a
        symlink, without its target being read: the original content of
        the plugins shared by several roles is recorded by the import
        rewriting, at its first encounter with each shared regular file,
        after its file-type checks, which skip a symlink to a directory
        - not by the copy, which reads no plugin file, so that the copy
        of the shared symlink does not fail.  The shared regular files
        are still converted from their original content for each role,
        and a role-dependent conversion conflict is still reported."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # each role has its own myutil - they are relocated to
            # different role-specific directories of the collection
            (role_path / "module_utils" / "myutil.py").write_text("# main util\n")
            (subrole_path / "module_utils" / "myutil.py").write_text("# sub util\n")
            # both roles have a pkg sub-directory with the same util0.py,
            # which imports the role's own myutil - the conversion of the
            # shared file is role-dependent - and a .py-named symlink to
            # the sub-directory, whose copy is shared by both roles
            for path in (role_path, subrole_path):
                (path / "module_utils" / "pkg").mkdir()
                (path / "module_utils" / "pkg" / "util0.py").write_text(
                    "import ansible.module_utils.myutil\n"
                )
                (path / "module_utils" / "link.py").symlink_to("pkg")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            # config must be set before the rewriting - see _plugin_file_key
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            copied_plugins = {}
            shared_content = {}
            plugin_roles = {}
            # the copy of the plugins of the sub-role, which encounters
            # the symlink and the pkg files already copied from the main
            # role with the same content, must not read them - the copy
            # of the shared symlink to the sub-directory used to fail,
            # because reading the link reads its target, a directory
            main_files = self.convert_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins, shared_content
            )
            sub_files = self.convert_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
                shared_content,
            )
            # the shared symlink is kept, and accepted for both roles
            link = module_utils_dir / "link.py"
            self.assertTrue(link.is_symlink())
            self.assertEqual(os.readlink(link), "pkg")
            self.assertIn(link, main_files)
            self.assertIn(link, sub_files)
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(
                main_files, role_path, "metrics", shared_content, plugin_roles
            )
            expected_metrics = (
                "import ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.myutil\n".format(namespace, collection_name)
            )
            # the shared file was converted for the main role
            self.assertEqual(
                (module_utils_dir / "pkg" / "util0.py").read_text(), expected_metrics
            )
            with self.assertLogs(level="ERROR") as cm:
                rewrite_plugin_imports(
                    sub_files,
                    subrole_path,
                    "private_metrics_subrole_pcp",
                    shared_content,
                    plugin_roles,
                )
            # the conversion of the shared file is role-dependent - the
            # conflict is reported, and the version of the main role is
            # kept, which proves the conversion of the sub-role was
            # computed from the recorded original content, not from the
            # content rewritten for the main role
            self.assertTrue(
                any(
                    "util0.py" in msg and "are rewritten differently" in msg
                    for msg in cm.output
                ),
                cm.output,
            )
            self.assertEqual(
                (module_utils_dir / "pkg" / "util0.py").read_text(), expected_metrics
            )
            # the original content of the shared file was recorded by the
            # rewriting, keyed by its resolved target
            key = Path(os.path.realpath(module_utils_dir / "pkg" / "util0.py"))
            self.assertIn(key, shared_content)
            self.assertEqual(
                shared_content[key], b"import ansible.module_utils.myutil\n"
            )
            # the shared symlink to the sub-directory is still a symlink,
            # and its target is a directory of the collection
            self.assertTrue(link.is_symlink())
            self.assertTrue((module_utils_dir / "pkg" / "util0.py").is_file())

    def test_convert_role_plugins_regular_over_symlink(self):
        """A regular source file is copied over a destination symlink,
        even when the symlink points at the source file itself: they are
        not treated as the same file, so that the collection holds a
        regular file, not a symlink to the source file outside the
        collection.  The early return for an already present plugin
        applies only when the destination is a regular file with the
        same content."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            modules_dir = dest_base_dir / "plugins" / "modules"
            modules_dir.mkdir(parents=True)
            # a stale symlink left over from a previous conversion of the
            # collection, pointing at the source file itself
            mainmod_src = role_path / "library" / "mainmod.py"
            (modules_dir / "mainmod.py").symlink_to(mainmod_src)
            # src and dest resolve to the same file - they are still not
            # treated as the same file
            self.assertTrue(os.path.samefile(mainmod_src, modules_dir / "mainmod.py"))
            copied_plugins = {}
            convert_role_plugins(role_path, dest_base_dir, "metrics", copied_plugins)
            # the regular file was copied over the symlink
            mainmod = modules_dir / "mainmod.py"
            self.assertFalse(mainmod.is_symlink())
            self.assertEqual(mainmod.read_text(), "# mainmod\n")
            # the early return applies when the destination is a regular
            # file with the same content: converting the role again does
            # not copy the plugins again
            with self.assertLogs(level="DEBUG") as cm:
                convert_role_plugins(
                    role_path, dest_base_dir, "metrics", copied_plugins
                )
            self.assertTrue(
                any(
                    "already present" in msg and "mainmod.py" in msg
                    for msg in cm.output
                ),
                cm.output,
            )
            self.assertFalse(mainmod.is_symlink())
            self.assertEqual(mainmod.read_text(), "# mainmod\n")

    def test_cli_plugin_collisions_before_task_conversion(self):
        """Both copy and rewrite conflicts fail the CLI before tasks are
        written.  The name checks which validate the plugins the roles
        ship - the callable-name pairs across the roles, and the
        builtin names which the tasks of the earlier conversions call -
        run before the plugins are copied: a conversion which they
        reject leaves no plugin files behind in the shared collection."""
        script = Path(__file__).resolve().parents[2] / "lsr_role2collection.py"
        for case in ("copy", "rewrite", "pair", "identical"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                main = top / "metrics"
                subrole = main / "roles" / "sub"
                for path in (main, subrole):
                    (path / "tasks").mkdir(parents=True)
                    (path / "tasks" / "main.yml").write_text("---\n- shared: {}\n")
                    (path / "library").mkdir()
                    (path / "module_utils").mkdir()
                    (path / "module_utils" / "helper.py").write_text("VALUE = 1\n")
                    plugin = (
                        "import ansible.module_utils.helper\n"
                        if case == "rewrite"
                        else "pass\n"
                    )
                    if case == "copy" and path == subrole:
                        plugin = "VALUE = 2\n"
                    if case == "pair" and path == subrole:
                        # the sub-role ships the action plugin with the
                        # name of the module of the main role - no role
                        # ships both, so the collection would pair the
                        # action plugin with the module of another role
                        (path / "action_plugins").mkdir()
                        (path / "action_plugins" / "shared.py").write_text(plugin)
                    else:
                        (path / "library" / "shared.py").write_text(plugin)

                dest = (
                    top
                    / "collections"
                    / "ansible_collections"
                    / namespace
                    / collection_name
                )
                modules = dest / "plugins" / "modules"
                if case != "pair":
                    # a stale entry at the plugin destination, replaced
                    # by the copy
                    modules.parent.mkdir(parents=True)
                    outside = top / "outside"
                    outside.mkdir()
                    modules.symlink_to(outside)

                result = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "--role",
                        "metrics",
                        "--new-role",
                        "metrics",
                        "--src-path",
                        str(main),
                        "--dest-path",
                        str(top / "collections"),
                        "--namespace",
                        namespace,
                        "--collection",
                        collection_name,
                    ],
                    capture_output=True,
                    text=True,
                )
                tasks = dest / "roles" / "metrics" / "tasks" / "main.yml"
                if case != "pair":
                    # the copy replaced the stale symlink at the plugin
                    # destination with a real directory
                    self.assertFalse(modules.is_symlink())
                    self.assertEqual(list(outside.iterdir()), [])
                if case == "identical":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(prefixdot + "shared:", tasks.read_text())
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("one of the plugins must be renamed", result.stderr)
                    self.assertFalse(tasks.exists())
                    if case == "pair":
                        # the rejected conversion leaves no plugin
                        # files in the shared collection
                        self.assertIn("Module shared is shipped by", result.stderr)
                        self.assertFalse(modules.exists())
                        action = dest / "plugins" / "action" / "shared.py"
                        self.assertFalse(action.exists())

    def test_rewrite_imports_through_module_utils_alias(self):
        """Inventory includes internal aliases and excludes external directories and cycles."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role = top / "metrics"
            utilities = role / "module_utils"
            pkg = utilities / "pkg"
            pkg.mkdir(parents=True)
            (pkg / "helper.py").write_text("VALUE = 1\n")
            (utilities / "alias").symlink_to("pkg")
            (pkg / "loop").symlink_to("..")
            outside = top / "outside"
            outside.mkdir()
            (outside / "helper.py").write_text("VALUE = 2\n")
            (utilities / "external").symlink_to(outside)
            library = role / "library"
            library.mkdir()
            external_import = (
                "from ansible.module_utils.common.text.converters import alias"
            )
            (library / "example.py").write_text(
                "from ansible.module_utils import alias\n"
                "from ansible.module_utils.alias import helper\n"
                + external_import
                + "\n"
            )
            dest = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            files = convert_role_plugins(role, dest, "metrics")
            module_utils_dir = dest / "plugins" / "module_utils"
            inventory = gather_module_utils_parts(module_utils_dir)
            self.assertIn([b"alias", b"helper"], inventory)
            self.assertFalse(
                any(b"loop" in part or b"external" in part for part in inventory)
            )
            config.update(
                namespace=namespace,
                collection=collection_name,
                dest_path=dest,
                module_utils_dir=module_utils_dir,
                module_utils=inventory,
            )
            rewrite_plugin_imports(files, role, "metrics")
            shared = f"ansible_collections.{prefixdot}plugins.module_utils"
            self.assertEqual(
                (dest / "plugins" / "modules" / "example.py").read_text(),
                f"from {shared} import alias\n"
                f"from {shared}.alias import helper\n" + external_import + "\n",
            )

    def test_convert_tests_plugin_symlinks(self):
        """The symlinks in the plugin directories of the role tests are
        converted to point to the plugins of the collection: the
        module_utils files are laid out with the same decision as the
        copy of the module_utils - see _module_utils_dest - a flat
        utility file is targeted under plugins/module_utils/ROLE/, the
        role-specific directory created by convert_role_plugins for the
        main role as well as for the sub-roles, while a sub-directory of
        module_utils, and the nested paths inside it, is targeted under
        plugins/module_utils/ as it is, shared by the roles of the
        collection."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            tests_dir = dest_base_dir / "tests"
            # the plugins of the main role and of the sub-role in the
            # collection - module_utils/myutil.py of the main role, and
            # module_utils/subutil.py of the sub-role, are relocated to
            # their role-specific directories
            (role_path / "module_utils" / "myutil.py").write_text("# myutil\n")
            # a nested utility of the sub-role - module_utils/subpkg/ is
            # copied under the shared plugins/module_utils/subpkg/
            (subrole_path / "module_utils" / "subpkg").mkdir()
            (subrole_path / "module_utils" / "subpkg" / "helper.py").write_text(
                "# helper\n"
            )
            copied_plugins = {}
            convert_role_plugins(role_path, dest_base_dir, "metrics", copied_plugins)
            convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            plugins_dir = dest_base_dir / "plugins"
            # the plugin directories of the tests of the main role and of
            # the sub-role, with symlinks pointing back to the plugin
            # directories of the roles
            tests_library = tests_dir / "metrics" / "library"
            tests_library.mkdir(parents=True)
            (tests_library / "mainmod.py").symlink_to(
                os.path.relpath(
                    role_path / "library" / "mainmod.py",
                    role_path / "tests" / "library",
                )
            )
            tests_module_utils = tests_dir / "metrics" / "module_utils"
            tests_module_utils.mkdir(parents=True)
            (tests_module_utils / "myutil.py").symlink_to(
                os.path.relpath(
                    role_path / "module_utils" / "myutil.py",
                    role_path / "tests" / "module_utils",
                )
            )
            # links to a nested utility of the main role - maindir/x.py in
            # create_plugin_test_tree - and to its sub-directory
            (tests_module_utils / "x.py").symlink_to(
                os.path.relpath(
                    role_path / "module_utils" / "maindir" / "x.py",
                    role_path / "tests" / "module_utils",
                )
            )
            (tests_module_utils / "maindir").symlink_to(
                os.path.relpath(
                    role_path / "module_utils" / "maindir",
                    role_path / "tests" / "module_utils",
                )
            )
            sub_tests_module_utils = (
                tests_dir / "private_metrics_subrole_pcp" / "module_utils"
            )
            sub_tests_module_utils.mkdir(parents=True)
            (sub_tests_module_utils / "subutil.py").symlink_to(
                os.path.relpath(
                    subrole_path / "module_utils" / "subutil.py",
                    subrole_path / "tests" / "module_utils",
                )
            )
            # a link to a nested utility of the sub-role
            (sub_tests_module_utils / "helper.py").symlink_to(
                os.path.relpath(
                    subrole_path / "module_utils" / "subpkg" / "helper.py",
                    subrole_path / "tests" / "module_utils",
                )
            )
            (tests_module_utils / "from_subrole.py").symlink_to(
                "../../roles/pcp/module_utils/subutil.py"
            )
            (sub_tests_module_utils / "from_main.py").symlink_to(
                "../../../../module_utils/myutil.py"
            )
            (role_path / "tests" / "module_utils").mkdir(parents=True, exist_ok=True)
            (role_path / "tests" / "alias").symlink_to("../module_utils")
            (tests_module_utils / "via_alias.py").symlink_to("../alias/myutil.py")
            (tests_module_utils / "unresolved.py").symlink_to("../alias/missing.py")
            role_names = {
                role_path: "metrics",
                subrole_path: "private_metrics_subrole_pcp",
            }
            convert_tests_plugin_symlinks(
                tests_dir / "metrics", "metrics", dest_base_dir, role_path, role_names
            )
            convert_tests_plugin_symlinks(
                tests_dir / "private_metrics_subrole_pcp",
                "private_metrics_subrole_pcp",
                dest_base_dir,
                subrole_path,
                role_names,
            )
            # the symlinks now point to the plugins of the collection,
            # and they resolve
            mainmod = tests_library / "mainmod.py"
            self.assertTrue(mainmod.is_symlink())
            self.assertEqual(
                os.path.realpath(mainmod),
                os.path.realpath(plugins_dir / "modules" / "mainmod.py"),
            )
            self.assertTrue(mainmod.exists())
            myutil = tests_module_utils / "myutil.py"
            self.assertTrue(myutil.is_symlink())
            self.assertEqual(
                os.path.realpath(myutil),
                os.path.realpath(
                    plugins_dir / "module_utils" / "metrics" / "myutil.py"
                ),
            )
            self.assertTrue(myutil.exists())
            subutil = sub_tests_module_utils / "subutil.py"
            self.assertTrue(subutil.is_symlink())
            self.assertEqual(
                os.path.realpath(subutil),
                os.path.realpath(
                    plugins_dir
                    / "module_utils"
                    / "private_metrics_subrole_pcp"
                    / "subutil.py"
                ),
            )
            self.assertTrue(subutil.exists())
            # a nested utility of the main role is targeted under the
            # shared plugins/module_utils/maindir/, like the copy of the
            # module_utils sub-directories - see _module_utils_dest
            x = tests_module_utils / "x.py"
            self.assertTrue(x.is_symlink())
            self.assertEqual(
                os.path.realpath(x),
                os.path.realpath(plugins_dir / "module_utils" / "maindir" / "x.py"),
            )
            self.assertTrue(x.exists())
            # a sub-directory of module_utils is targeted under the shared
            # plugins/module_utils/ as it is
            maindir = tests_module_utils / "maindir"
            self.assertTrue(maindir.is_symlink())
            self.assertEqual(
                os.path.realpath(maindir),
                os.path.realpath(plugins_dir / "module_utils" / "maindir"),
            )
            self.assertTrue(maindir.exists())
            # a nested utility of the sub-role is targeted under the
            # shared plugins/module_utils/subpkg/ too
            helper = sub_tests_module_utils / "helper.py"
            self.assertTrue(helper.is_symlink())
            self.assertEqual(
                os.path.realpath(helper),
                os.path.realpath(plugins_dir / "module_utils" / "subpkg" / "helper.py"),
            )
            self.assertTrue(helper.exists())
            self.assertEqual(
                (tests_module_utils / "from_subrole.py").resolve(), subutil.resolve()
            )
            self.assertEqual(
                (sub_tests_module_utils / "from_main.py").resolve(), myutil.resolve()
            )

            self.assertEqual(
                (tests_module_utils / "via_alias.py").resolve(), myutil.resolve()
            )
            self.assertEqual(
                os.readlink(tests_module_utils / "unresolved.py"), "../alias/missing.py"
            )

    def test_rewrite_plugin_imports(self):
        """Rewrite the ansible.module_utils imports of sub-role plugins to
        use the collection module_utils of the sub-role."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            (subrole_path / "library" / "pcp_push.py").write_text(
                "import ansible.module_utils.subutil\n"
                "from ansible.module_utils import subutil, basic\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(
                plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "pcp_push.py").read_text(),
                "import ansible_collections.{0}.{1}.plugins.module_utils."
                "private_metrics_subrole_pcp.subutil\n"
                "from ansible_collections.{0}.{1}.plugins.module_utils."
                "private_metrics_subrole_pcp import subutil\n"
                "from ansible.module_utils import basic\n".format(
                    namespace, collection_name
                ),
            )

    def test_rewrite_plugin_imports_root_level_external(self):
        """A root-level `from ansible.module_utils import ...` import of a
        name which resolves to an external ansible utility is left on the
        original path, even when a module_utils sub-directory of the same
        name, provided by a sub-role, is present in the converted tree:
        the names of a root-level import list are resolved against the
        module_utils of the role being converted, by _rewrite_root_from_imports -
        not against the module_utils of the whole converted tree, like
        the names of a dotted import, by from_replace, which does not
        match the root-level imports at all.  A root-level import of the
        module_utils sub-directory of the sub-role itself is still
        rewritten to the shared collection module_utils package."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the plugin of the main role imports an external ansible
            # utility with a root-level import
            (role_path / "library" / "use_basic.py").write_text(
                "from ansible.module_utils import basic\n"
                "assert basic.__name__ == 'ansible.module_utils.basic'\n"
            )
            # the sub-role provides a module_utils sub-directory of the
            # same name as the external utility - it is copied to the
            # shared plugins/module_utils/basic/
            basic_pkg = subrole_path / "module_utils" / "basic"
            basic_pkg.mkdir()
            (basic_pkg / "__init__.py").write_text("# basic\n")
            # the plugin of the sub-role imports its own module_utils
            # sub-directory with a root-level import
            (subrole_path / "library" / "pcp_push.py").write_text(
                "from ansible.module_utils import basic\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            # the main role and the sub-role are converted first - the
            # module_utils of the sub-roles, copied to the top-level
            # plugins directory, are taken into account when the imports
            # of the main role plugins are rewritten - see convert
            main_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # the module_utils sub-directory of the sub-role is present
            # in the converted tree
            self.assertIn([b"basic"], config["module_utils"])
            config["additional_rewrites"] = []
            rewrite_plugin_imports(main_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_files, subrole_path, "private_metrics_subrole_pcp"
            )
            # the external root-level import of the main role plugin is
            # kept on the original path - it is not redirected to the
            # collection module_utils
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "use_basic.py").read_text(),
                "from ansible.module_utils import basic\n"
                "assert basic.__name__ == 'ansible.module_utils.basic'\n",
            )
            # the root-level import of the module_utils sub-directory of
            # the sub-role is rewritten to the shared collection
            # module_utils package
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "pcp_push.py").read_text(),
                "from ansible_collections.{0}.{1}.plugins.module_utils "
                "import basic\n".format(namespace, collection_name),
            )

    def test_rewrite_plugin_imports_root_level_paren_comment(self):
        """The closing parenthesis of the parenthesized form of a
        root-level `from ansible.module_utils import ...` import is
        located outside comments: a comment inside the import list may
        contain a closing parenthesis, and all the imported names,
        including those after such a comment, are captured and resolved
        - a role utility after the comment is rewritten to the
        collection module_utils, an external ansible utility after the
        comment keeps the ansible.module_utils path, and an import
        whose names all resolve to the same collection package is
        rewritten with the original import list preserved verbatim,
        with its comment."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            module_utils = role_path / "module_utils"
            module_utils.mkdir(parents=True)
            (module_utils / "util0.py").write_text("VAL = 'util0'\n")
            (module_utils / "util1.py").write_text("VAL = 'util1'\n")
            library = role_path / "library"
            library.mkdir()
            (library / "pushmod.py").write_text(
                "from ansible.module_utils import (basic,  # (external)\n"
                "    util0)\n"
                "from ansible.module_utils import (util0,  # (role)\n"
                "    basic)\n"
                "from ansible.module_utils import (util0,  # (role)\n"
                "    util1)\n"
                "from ansible.module_utils import (util0, util1)  # (both)\n"
                "from ansible.module_utils import (\n"
                "    basic,  # (external)\n"
                "    util0,\n"
                ")\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(plugin_files, role_path, "metrics")
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "pushmod.py").read_text(),
                "from ansible.module_utils import basic\n"
                "from ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics import util0\n"
                "from ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics import util0\n"
                "from ansible.module_utils import basic\n"
                "from ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics import (util0,  # (role)\n"
                "    util1)\n"
                "from ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics import (util0, util1)  # (both)\n"
                "from ansible.module_utils import basic\n"
                "from ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics import util0\n".format(namespace, collection_name),
            )

    def test_rewrite_plugin_imports_bare_names(self):
        """A bare utility name of an ansible.module_utils import is
        qualified with the role only when the source role contains the
        corresponding flat module_utils .py file: a bare name which the
        role provides neither as a flat .py file nor as a module_utils
        sub-directory is left unchanged, in both the import and the
        from-import form - an external ansible.module_utils module keeps
        its original path, and a name of an import list which matches a
        module_utils sub-directory of the converted tree does not
        redirect the module path to the collection.  A bare name of a
        module_utils sub-directory of the role keeps its bare name and
        is rewritten to the shared collection module_utils."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            module_utils = role_path / "module_utils"
            module_utils.mkdir(parents=True)
            # a flat utility file of the role
            (module_utils / "util0.py").write_text("VAL = 'util0'\n")
            # a module_utils sub-directory of the role
            (module_utils / "argutil").mkdir()
            (module_utils / "argutil" / "__init__.py").write_text("")
            (module_utils / "argutil" / "helper.py").write_text("VAL = 'helper'\n")
            library = role_path / "library"
            library.mkdir()
            # the bare names which the role does not provide: `common`
            # and `basic` are external ansible modules, and the name
            # `argutil` of the import list matches the module_utils
            # sub-directory of the role, present in the converted tree
            (library / "use_basic.py").write_text(
                "import ansible.module_utils.common\n"
                "from ansible.module_utils.common import argutil\n"
                "from ansible.module_utils.basic import AnsibleModule\n"
            )
            # the bare names which the role provides: the flat utility
            # file and the module_utils sub-directory
            (library / "use_util.py").write_text(
                "import ansible.module_utils.util0\n"
                "from ansible.module_utils.util0 import VAL\n"
                "from ansible.module_utils.argutil import helper\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(plugin_files, role_path, "metrics")
            # the bare names which the role does not provide are left
            # unchanged, in both the import and the from-import form
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "use_basic.py").read_text(),
                "import ansible.module_utils.common\n"
                "from ansible.module_utils.common import argutil\n"
                "from ansible.module_utils.basic import AnsibleModule\n",
            )
            # the flat utility file of the role is qualified with the
            # role, and its module_utils sub-directory is rewritten to
            # the shared collection module_utils
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "use_util.py").read_text(),
                "import ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.util0\n"
                "from ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.util0 import VAL\n"
                "from ansible_collections.{0}.{1}.plugins.module_utils."
                "argutil import helper\n".format(namespace, collection_name),
            )

    def test_rewrite_plugin_imports_references(self):
        """References to the original module path, in the files processed
        after the import was rewritten, are rewritten to the collection
        module path generated for the import.  The explicitly aliased
        imports are preserved unchanged, with their aliases, and are not
        recorded for the subsequent rewrites."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            library = role_path / "library"
            library.mkdir(parents=True)
            (library / "mod0.py").write_text("import ansible.module_utils.util0\n")
            # mod1.py is processed after mod0.py:
            # - the comma-listed import is not matched by IMPORT_RE, so its
            #   module path is rewritten using the rewrite recorded for
            #   mod0.py, and the `as myutil` alias is preserved
            # - the explicitly aliased import is rewritten with its alias
            #   preserved, and is not recorded for subsequent rewrites
            # - the string reference to the module path is rewritten too
            (library / "mod1.py").write_text(
                "import os, ansible.module_utils.util0 as myutil\n"
                "import ansible.module_utils.util0 as myutil2\n"
                "MODPATH = 'ansible.module_utils.util0'\n"
            )
            module_utils = role_path / "module_utils"
            module_utils.mkdir()
            (module_utils / "util0.py").write_text("# util0\n")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(plugin_files, role_path, "metrics")
            coll_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils.metrics.util0".format(
                    namespace, collection_name
                )
            )
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "mod0.py").read_text(),
                "import {0}\n".format(coll_path),
            )
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "mod1.py").read_text(),
                "import os, {0} as myutil\n"
                "import {0} as myutil2\n"
                "MODPATH = '{0}'\n".format(coll_path),
            )
            # only the plain import of mod0.py was recorded - the explicitly
            # aliased imports were not
            self.assertEqual(
                config["additional_rewrites"],
                [
                    (
                        b"ansible.module_utils.util0",
                        b"ansible_collections.%s.%s.plugins.module_utils.metrics.util0"
                        % (
                            bytes(namespace, "utf-8"),
                            bytes(collection_name, "utf-8"),
                        ),
                    )
                ],
            )

    def test_rewrite_plugin_imports_references_order(self):
        """The rewrites recorded for the imports are applied to all the
        files of the role, after all of them were recorded: the output
        does not depend on the order of the sibling files - a
        comma-listed import like `import os, ansible.module_utils.util0
        as myutil` is resolved clause by clause, with its ` as myutil`
        alias preserved, and a reference to the original module path,
        in a string, is rewritten also when its file sorts before the
        file which holds the plain import of the module."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            library = role_path / "library"
            library.mkdir(parents=True)
            module_utils = role_path / "module_utils"
            module_utils.mkdir()
            (module_utils / "util0.py").write_text("# util0\n")
            # aaa_comma.py sorts before zzz_plain.py
            (library / "aaa_comma.py").write_text(
                "import os, ansible.module_utils.util0 as myutil\n"
                "MODPATH = 'ansible.module_utils.util0'\n"
            )
            (library / "zzz_plain.py").write_text("import ansible.module_utils.util0\n")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(plugin_files, role_path, "metrics")
            coll_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils.metrics.util0".format(
                    namespace, collection_name
                )
            )
            # the comma-listed import and the string reference in
            # aaa_comma.py are rewritten using the rewrite recorded for
            # the plain import in zzz_plain.py, which is processed after
            # it - with its ` as myutil` alias preserved
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "aaa_comma.py").read_text(),
                "import os, {0} as myutil\n" "MODPATH = '{0}'\n".format(coll_path),
            )
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "zzz_plain.py").read_text(),
                "import {0}\n".format(coll_path),
            )

    def test_rewrite_plugin_imports_alias_binding(self):
        """An import without an alias of a module which is in the
        converted tree but not in the module_utils of the role being
        converted - e.g. a utility of another role of the collection,
        referenced by its role-qualified path - stays without an alias:
        it binds the top-level collection package, and the references to
        the original module path are rewritten to the collection module
        path, which they resolve through - the paths are distinct, so
        the references of several such imports cannot collide, unlike
        aliases derived from the basenames of the modules - verified by
        running the converted plugin."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the main role utility has a run() function
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            # a utility with the SAME basename in a module_utils
            # sub-directory of the main role - the two role-qualified
            # imports of the sub-role plugin below must not be assigned
            # the same basename-derived alias, which would collide
            (role_path / "module_utils" / "maindir" / "mainutil.py").write_text(
                "def run():\n    return 'maindir mainutil.run() called'\n"
            )
            # the sub-role plugin imports both by their role-qualified
            # paths, without aliases, and calls them through the
            # qualified references
            (subrole_path / "library" / "pcp_push.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "import ansible.module_utils.maindir.mainutil\n"
                "assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "assert ansible.module_utils.maindir.mainutil.run() =="
                " 'maindir mainutil.run() called'\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            main_plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # each role's plugins are rewritten in their own pass, with
            # their own recorded rewrites - like in convert_role
            rewrite_plugin_imports(main_plugin_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            pcp_push = dest_base_dir / "plugins" / "modules" / "pcp_push.py"
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            maindir_mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "maindir.mainutil".format(namespace, collection_name)
            )
            self.assertEqual(
                pcp_push.read_text(),
                "import {0}\n"
                "import {1}\n"
                "assert {0}.run() == 'mainutil.run() called'\n"
                "assert {1}.run() == 'maindir mainutil.run() called'\n".format(
                    mainutil_path, maindir_mainutil_path
                ),
            )
            # the recorded rewrites are the distinct collection module
            # paths, which the references resolve through
            self.assertEqual(
                config["additional_rewrites"],
                [
                    (
                        b"ansible.module_utils.metrics.mainutil",
                        bytes(mainutil_path, "utf-8"),
                    ),
                    (
                        b"ansible.module_utils.maindir.mainutil",
                        bytes(maindir_mainutil_path, "utf-8"),
                    ),
                ],
            )
            # the run() calls resolve through the names bound by the
            # generated imports
            result = run_plugin(pcp_push, dest_base_dir.parents[2])
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_import_comment(self):
        """A trailing comment of an import statement is not an ` as
        alias` part - even a comment containing the word `as` - and is
        preserved in the rewritten import: an import with a comment but
        without an alias is recorded like an unaliased import, so that
        the later uses of the module path, like a call of run(), are
        updated - in the import's own file as well as in the files
        processed after it - and the converted plugin runs."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the utilities have a run() function
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            (subrole_path / "module_utils" / "subutil.py").write_text(
                "def run():\n    return 'subutil.run() called'\n"
            )
            # the imports have trailing comments - one of them contains
            # the word `as`, which is part of the comment, not an alias -
            # and the call uses the module path
            (subrole_path / "library" / "pcp_push.py").write_text(
                "import ansible.module_utils.subutil"
                "  # noqa - a utility of this role\n"
                "import ansible.module_utils.metrics.mainutil"
                "  # as used by the main role\n"
                "ansible.module_utils.subutil.run()\n"
            )
            # subtest.py is processed after pcp_push.py - its reference
            # is updated using the rewrite recorded for the import in
            # pcp_push.py
            (subrole_path / "test_plugins" / "subtest.py").write_text(
                "ansible.module_utils.subutil.run()\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            main_plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # each role's plugins are rewritten in their own pass, with
            # their own recorded rewrites - like in convert_role
            rewrite_plugin_imports(main_plugin_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            subutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "private_metrics_subrole_pcp.subutil".format(namespace, collection_name)
            )
            pcp_push = dest_base_dir / "plugins" / "modules" / "pcp_push.py"
            self.assertEqual(
                pcp_push.read_text(),
                f"import {subutil_path}  # noqa - a utility of this role\n"
                "import ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil"
                "  # as used by the main role\n"
                f"{subutil_path}.run()\n".format(namespace, collection_name),
            )
            subtest = dest_base_dir / "plugins" / "test" / "subtest.py"
            self.assertEqual(
                subtest.read_text(),
                f"{subutil_path}.run()\n",
            )
            # the imports without aliases recorded the reference rewrites:
            # the distinct collection module paths, which the references
            # resolve through
            self.assertEqual(
                config["additional_rewrites"],
                [
                    (
                        b"ansible.module_utils.subutil",
                        bytes(subutil_path, "utf-8"),
                    ),
                    (
                        b"ansible.module_utils.metrics.mainutil",
                        bytes(
                            "ansible_collections.{0}.{1}.plugins.module_utils."
                            "metrics.mainutil".format(namespace, collection_name),
                            "utf-8",
                        ),
                    ),
                ],
            )
            # the run() call resolves through the name bound by the
            # generated import
            result = run_plugin(pcp_push, dest_base_dir.parents[2])
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope(self):
        """The references to the module of an explicitly aliased import
                which are within the scope of the alias are rewritten to the
        alias - the only name an aliased import binds: the additional rewrites,
        recorded for the imports without aliases, rewrite the references to the
        collection module path, which does not resolve through an aliased
        import.  The scope of the alias starts at the end of the import
        statement, and ends at the end of the enclosing block - the end of the
        file for a module-level import, the first line indented less than the
        import for a local import - so the references outside it keep the full
        collection module path - while a plugin with only an aliased import,
        which calls the alias, is rewritten only in its import - verified by
        running the converted plugins."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the main role utility has a run() function
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            # the sub-role plugin has an unaliased import - which records
            # the additional rewrite applied to all the files - and
            # module-level references, and a local aliased import with a
            # reference in its scope
            (subrole_path / "library" / "pcp_push.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "\n"
                "def local():\n"
                "    import ansible.module_utils.metrics.mainutil as u\n"
                "    assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "\n"
                "assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "local()\n"
            )
            # this plugin has ONLY the aliased import, and it calls the
            # alias, the only name the import binds - as a plugin with
            # an aliased import does - so its source is valid before the
            # conversion: the conversion rewrites only the import, to
            # the collection module path, and the reference through the
            # alias must still resolve
            (subrole_path / "test_plugins" / "subtest.py").write_text(
                "import ansible.module_utils.metrics.mainutil as u\n"
                "assert u.run() == 'mainutil.run() called'\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            main_plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # each role's plugins are rewritten in their own pass, with
            # their own recorded rewrites - like in convert_role
            rewrite_plugin_imports(main_plugin_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            pcp_push = dest_base_dir / "plugins" / "modules" / "pcp_push.py"
            # the reference within the scope of the local alias is
            # rewritten to the alias; the references outside it keep the
            # full collection module path
            self.assertEqual(
                pcp_push.read_text(),
                "import {0}\n"
                "assert {0}.run() == 'mainutil.run() called'\n"
                "\n"
                "def local():\n"
                "    import {0} as u\n"
                "    assert u.run() == 'mainutil.run() called'\n"
                "\n"
                "assert {0}.run() == 'mainutil.run() called'\n"
                "local()\n".format(mainutil_path),
            )
            # the plugin with only the aliased import keeps calling the
            # alias - only its import is rewritten, to the collection
            # module path, and the reference through the alias still
            # resolves
            subtest = dest_base_dir / "plugins" / "test" / "subtest.py"
            self.assertEqual(
                subtest.read_text(),
                "import {0} as u\n"
                "assert u.run() == 'mainutil.run() called'\n".format(mainutil_path),
            )
            # the plugins run - the references resolve through the names
            # bound by their imports
            for plugin in (pcp_push, subtest):
                result = run_plugin(plugin, dest_base_dir.parents[2])
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope_strings(self):
        """The alias substitution applies only to the code of the
        plugin: a module path inside a string literal - a plain string,
        a literal chunk of an f-string, or a docstring - is the path of
        the module, not a name bound by the aliased import, so it keeps
        the qualified module path - the original one when no additional
        rewrite was recorded for the module, as for a role whose plugins
        hold only aliased imports, and the collection one, which the
        additional rewrites substitute for the original path everywhere
        in the files, in the code and in the strings alike; a module
        path in the expression part of an f-string is code, and is
        rewritten to the alias - verified by running the converted
        plugins."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the main role utility has a run() function
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            # the main role plugin holds only the aliased import - no
            # additional rewrite is recorded for the module in its pass
            # - and a module path in a string literal, which keeps the
            # original path
            (role_path / "library" / "mainmod.py").write_text(
                "import ansible.module_utils.metrics.mainutil as u\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "MODSRC = 'ansible.module_utils.metrics.mainutil.run'\n"
            )
            # the sub-role plugin holds an unaliased import too - which
            # records the additional rewrite applied to all the files -
            # and module paths in the code, in the expression part of an
            # f-string, and in the string literals, which must keep the
            # collection module path the additional rewrite put there
            (subrole_path / "library" / "pcp_push.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "import ansible.module_utils.metrics.mainutil as u\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "MODCODE = 'ansible.module_utils.metrics.mainutil.run'\n"
                "FMTCODE = f'run={ansible.module_utils.metrics.mainutil.run()}'\n"
                "FMTPATH = f'path=ansible.module_utils.metrics.mainutil.run'\n"
                "\n"
                "\n"
                "def doc():\n"
                '    """See ansible.module_utils.metrics.mainutil.run for details,\n'
                "    and ansible.module_utils.metrics.mainutil as well.\n"
                '    """\n'
                "    return 1\n"
                "\n"
                "\n"
                "assert doc() == 1\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            main_plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # each role's plugins are rewritten in their own pass, with
            # their own recorded rewrites - like in convert_role
            rewrite_plugin_imports(main_plugin_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            # the string literal of the alias-only plugin keeps the
            # original module path - no additional rewrite was recorded
            # for the module in its pass
            mainmod = dest_base_dir / "plugins" / "modules" / "mainmod.py"
            self.assertEqual(
                mainmod.read_text(),
                "import {0} as u\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "MODSRC = 'ansible.module_utils.metrics.mainutil.run'\n".format(
                    mainutil_path
                ),
            )
            # the string literals of the sub-role plugin keep the
            # collection module path the additional rewrite put there,
            # while the code - including the expression part of the
            # f-string - is rewritten to the alias
            pcp_push = dest_base_dir / "plugins" / "modules" / "pcp_push.py"
            self.assertEqual(
                pcp_push.read_text(),
                "import {0}\n"
                "import {0} as u\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "MODCODE = '{0}.run'\n"
                "FMTCODE = f'run={{u.run()}}'\n"
                "FMTPATH = f'path={0}.run'\n"
                "\n"
                "\n"
                "def doc():\n"
                '    """See {0}.run for details,\n'
                "    and {0} as well.\n"
                '    """\n'
                "    return 1\n"
                "\n"
                "\n"
                "assert doc() == 1\n".format(mainutil_path),
            )
            # the plugins run - the references resolve through the names
            # bound by their imports
            for plugin in (mainmod, pcp_push):
                result = run_plugin(plugin, dest_base_dir.parents[2])
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope_encoding(self):
        """The exclusion spans of the alias substitution align with the
        bytes being edited: the column offsets of the ast are UTF-8
        byte offsets, while the plugin may be encoded in another source
        encoding - the substitution parses and edits a consistent UTF-8
        representation of the file, and encodes the result back to the
        source encoding.  In a latin-1 encoded plugin, the non-ASCII
        characters of a string literal shift the spans of everything
        which follows them on the same line: the code reference right
        after the string is still rewritten to the alias - it used to
        be wrongly excluded, keeping the original module path, which
        does not resolve through the aliased import - and the module
        path inside a string literal further down the line keeps the
        original path - it used to be wrongly rewritten to the alias -
        while the non-ASCII characters are preserved - verified by
        running the converted plugin. The unaliased variant exercises an
        ordinary path rewrite next to a statement boundary."""
        for aliased in (True, False):
            with self.subTest(aliased=aliased):
                self.check_plugin_imports_encoding(aliased)

    def check_plugin_imports_encoding(self, aliased):
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the main role utility has a run() function
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            # 80 accents in the string literal of each line: in latin-1
            # each one is a single byte, while the ast column offsets
            # count it as the two bytes of its UTF-8 encoding - they
            # shift the spans which follow them on the line by 80
            # bytes; enough code between the accented string and the
            # path string to push the path string past the shifted end
            # of the span of the accented string
            accents = "é" * 80
            pad = " + ".join(["str(0)"] * 12)
            # the plugin holds only the aliased import - no additional
            # rewrite is recorded for the module - a code reference on
            # the line of the accented string, and a module path inside
            # a string literal on another such line
            source = (
                "# -*- coding: latin-1 -*-\n"
                "import ansible.module_utils.metrics.mainutil as u\n"
                "\n"
                "CALL = '{0}'; RESULT ="
                " ansible.module_utils.metrics.mainutil.run()\n"
                "MIXED = '{0}'; PAD = {1}; PATH ="
                " 'ansible.module_utils.metrics.mainutil.run'\n"
                "\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "assert RESULT == 'mainutil.run() called'\n"
                "assert PATH == 'ansible.module_utils.metrics.mainutil.run'\n"
                "assert CALL == MIXED == '{0}'\n"
            ).format(accents, pad)
            if not aliased:
                source = source.replace(" as u\n", "; sentinel = 1\n")
                source = source.replace(
                    "assert u.run()",
                    "assert ansible.module_utils.metrics.mainutil.run()",
                )
            (subrole_path / "library" / "pcp_push.py").write_bytes(
                source.encode("latin-1")
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            main_plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # each role's plugins are rewritten in their own pass, with
            # their own recorded rewrites - like in convert_role
            rewrite_plugin_imports(main_plugin_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            # the code reference on the line of the accented string is
            # rewritten to the alias, the module path inside the string
            # literal keeps the original path, and the accents are
            # preserved as the single latin-1 bytes they were
            pcp_push = dest_base_dir / "plugins" / "modules" / "pcp_push.py"
            expected = (
                "# -*- coding: latin-1 -*-\n"
                "import {0} as u\n"
                "\n"
                "CALL = '{1}'; RESULT = u.run()\n"
                "MIXED = '{1}'; PAD = {2}; PATH ="
                " 'ansible.module_utils.metrics.mainutil.run'\n"
                "\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "assert RESULT == 'mainutil.run() called'\n"
                "assert PATH == 'ansible.module_utils.metrics.mainutil.run'\n"
                "assert CALL == MIXED == '{1}'\n"
            ).format(mainutil_path, accents, pad)
            if not aliased:
                expected = (
                    expected.replace(" as u\n", "; sentinel = 1\n")
                    .replace("u.run()", mainutil_path + ".run()")
                    .replace("ansible.module_utils.metrics.mainutil", mainutil_path)
                )
            self.assertEqual(pcp_push.read_bytes(), expected.encode("latin-1"))
            # the plugin runs - the references resolve through the
            # alias, and the accents decode as latin-1
            result = run_plugin(pcp_push, dest_base_dir.parents[2])
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope_shadowed(self):
        """The alias substitution skips the qualified references inside
        the functions which bind the alias name - as a parameter or as
        a local variable, including a parameter of a lambda, and of a
        function nested in another one: the alias is shadowed there, so
        the references keep the qualified collection module path, which
        resolves through the top-level package of the collection, bound
        by the unaliased import, not through the shadowed name - while
        the references in the functions which do not bind the alias
        name are still rewritten to the alias - also in a function with
        a local aliased import which defines the scope, as in
        test_rewrite_plugin_imports_alias_scope.  The function scopes
        and the bindings are identified from the Python syntax of the
        file - verified by running the converted plugin."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the main role utility has a run() function
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            # the sub-role plugin holds an unaliased import too - which
            # binds the top-level collection package, through which the
            # qualified references kept in the shadowed functions
            # resolve - and functions which bind the alias name in
            # several ways, and functions which do not
            (subrole_path / "library" / "pcp_push.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "import ansible.module_utils.metrics.mainutil as u\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "\n"
                "\n"
                "def param(u):\n"
                "    # the parameter shadows the alias\n"
                "    return ansible.module_utils.metrics.mainutil.run() + str(u)\n"
                "\n"
                "\n"
                "def local():\n"
                "    u = 'shadowed'\n"
                "    return ansible.module_utils.metrics.mainutil.run() + u\n"
                "\n"
                "\n"
                "def nested():\n"
                "    def inner(u):\n"
                "        return ansible.module_utils.metrics.mainutil.run() + str(u)\n"
                "    assert inner(1) == 'mainutil.run() called1'\n"
                "    return ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "\n"
                "def clean(x):\n"
                "    # does not bind the alias name - the body is deferred,\n"
                "    # and the loop below rebinds the alias\n"
                "    return ansible.module_utils.metrics.mainutil.run() + str(x)\n"
                "\n"
                "\n"
                "LAMBDA = lambda u: ansible.module_utils.metrics.mainutil.run()"
                " + str(u)\n"
                "\n"
                "def localimport():\n"
                "    import ansible.module_utils.metrics.mainutil as u\n"
                "    return ansible.module_utils.metrics.mainutil.run() + u.run()\n"
                "\n"
                "assert param(2) == 'mainutil.run() called2'\n"
                "assert local() == 'mainutil.run() calledshadowed'\n"
                "assert nested() == 'mainutil.run() called'\n"
                "assert clean(3) == 'mainutil.run() called3'\n"
                "assert LAMBDA(4) == 'mainutil.run() called4'\n"
                "assert localimport() == 'mainutil.run() called"
                "mainutil.run() called'\n"
                "class Shadowed:\n"
                "    u = None\n"
                "    result = ansible.module_utils.metrics.mainutil.run()\n"
                "    @staticmethod\n"
                "    def method():\n"
                "        return ansible.module_utils.metrics.mainutil.run()\n"
                "assert Shadowed.result == Shadowed.method() == 'mainutil.run() called'\n"
                "class Clean:\n"
                "    result = ansible.module_utils.metrics.mainutil.run()\n"
                "assert Clean.result == 'mainutil.run() called'\n"
                "for _ in range(2):\n"
                "    assert ansible.module_utils.metrics.mainutil.run() == 'mainutil.run() called'\n"
                "    u = None\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            main_plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # each role's plugins are rewritten in their own pass, with
            # their own recorded rewrites - like in convert_role
            rewrite_plugin_imports(main_plugin_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            # the references inside the functions which bind the alias
            # name keep the qualified collection module path - also the
            # function which binds it through an import of its own -
            # and so do the deferred bodies of the functions which do
            # not bind it, because the loop at the end rebinds the
            # alias, and a deferred body may be invoked after it - only
            # the immediate module-level references are rewritten to
            # the alias
            pcp_push = dest_base_dir / "plugins" / "modules" / "pcp_push.py"
            self.assertEqual(
                pcp_push.read_text(),
                "import {0}\n"
                "import {0} as u\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "\n"
                "\n"
                "def param(u):\n"
                "    # the parameter shadows the alias\n"
                "    return {0}.run() + str(u)\n"
                "\n"
                "\n"
                "def local():\n"
                "    u = 'shadowed'\n"
                "    return {0}.run() + u\n"
                "\n"
                "\n"
                "def nested():\n"
                "    def inner(u):\n"
                "        return {0}.run() + str(u)\n"
                "    assert inner(1) == 'mainutil.run() called1'\n"
                "    return {0}.run()\n"
                "\n"
                "\n"
                "def clean(x):\n"
                "    # does not bind the alias name - the body is deferred,\n"
                "    # and the loop below rebinds the alias\n"
                "    return {0}.run() + str(x)\n"
                "\n"
                "\n"
                "LAMBDA = lambda u: {0}.run() + str(u)\n"
                "\n"
                "def localimport():\n"
                "    import {0} as u\n"
                "    return {0}.run() + u.run()\n"
                "\n"
                "assert param(2) == 'mainutil.run() called2'\n"
                "assert local() == 'mainutil.run() calledshadowed'\n"
                "assert nested() == 'mainutil.run() called'\n"
                "assert clean(3) == 'mainutil.run() called3'\n"
                "assert LAMBDA(4) == 'mainutil.run() called4'\n"
                "assert localimport() == 'mainutil.run() called"
                "mainutil.run() called'\n"
                "class Shadowed:\n"
                "    u = None\n"
                "    result = {0}.run()\n"
                "    @staticmethod\n"
                "    def method():\n"
                "        return {0}.run()\n"
                "assert Shadowed.result == Shadowed.method() == 'mainutil.run() called'\n"
                "class Clean:\n"
                "    result = u.run()\n"
                "assert Clean.result == 'mainutil.run() called'\n"
                "for _ in range(2):\n"
                "    assert {0}.run() == 'mainutil.run() called'\n"
                "    u = None\n".format(mainutil_path),
            )
            # the plugin runs - the references resolve, through the
            # alias where it is not shadowed, and through the top-level
            # package where it is
            result = run_plugin(pcp_push, dest_base_dir.parents[2])
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope_match_captures(self):
        """A capture pattern of a case of a match statement - `case u`,
        `case P as u`, `case [*u]`, `case {**u}` - binds its name in the
        scope which encloses the match: a function whose match captures
        the alias name shadows it like a local variable, and a
        module-level match which captures it rebinds it - the capture
        was not recognized as a binding, so the qualified references
        inside such a function, and after such a match, were rewritten
        to the alias, which resolves to the captured value there, not
        to the module.  They keep the qualified collection module path,
        which resolves through the top-level package of the collection,
        while the references which no capture shadows - also in a
        function whose match captures another name - are still
        rewritten to the alias - verified by running the converted
        plugins."""
        if sys.version_info < (3, 10):
            self.skipTest("match statements need Python 3.10")
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the main role utility has a run() function
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            # the sub-role plugin holds an unaliased import too - which
            # binds the top-level collection package, through which the
            # qualified references kept in the shadowed functions
            # resolve - and functions whose matches capture the alias
            # name in every form, and a function whose match captures
            # another name
            (subrole_path / "library" / "pcp_push.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "import ansible.module_utils.metrics.mainutil as u\n"
                "assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "\n"
                "\n"
                "def capture(x):\n"
                "    match x:\n"
                "        case [v]:\n"
                "            # a capture of another name does not shadow"
                " the alias\n"
                "            return ansible.module_utils.metrics.mainutil.run()"
                " + str(v)\n"
                "        case u:\n"
                "            # the capture pattern shadows the alias\n"
                "            return ansible.module_utils.metrics.mainutil.run()"
                " + str(u)\n"
                "    return ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "\n"
                "def capture_as(x):\n"
                "    match x:\n"
                "        case [int(), *u]:\n"
                "            # the star capture shadows the alias\n"
                "            return ansible.module_utils.metrics.mainutil.run()"
                " + str(u)\n"
                "    return ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "\n"
                "def capture_rest(x):\n"
                "    match x:\n"
                "        case {'k': 1, **u}:\n"
                "            # the rest capture shadows the alias\n"
                "            return ansible.module_utils.metrics.mainutil.run()"
                " + str(u)\n"
                "    return ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "\n"
                "def capture_other(x):\n"
                "    match x:\n"
                "        case [v]:\n"
                "            # the capture of another name does not shadow"
                " the alias\n"
                "            return ansible.module_utils.metrics.mainutil.run()"
                " + str(v)\n"
                "    return ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "\n"
                "assert capture(1) == 'mainutil.run() called1'\n"
                "assert capture('x') == 'mainutil.run() calledx'\n"
                "assert capture([5]) == 'mainutil.run() called5'\n"
                "assert capture_as([1, 2]) == 'mainutil.run() called[2]'\n"
                "assert capture_as([1]) == 'mainutil.run() called[]'\n"
                "assert capture_rest({'k': 1}) == 'mainutil.run() called{}'\n"
                "assert capture_rest({'k': 1, 'a': 2}) =="
                " \"mainutil.run() called{'a': 2}\"\n"
                "assert capture_other([3]) == 'mainutil.run() called3'\n"
                "assert capture_other(3) == 'mainutil.run() called'\n"
            )
            # a module-level match which captures the alias name
            (subrole_path / "library" / "pcp_pull.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "import ansible.module_utils.metrics.mainutil as u\n"
                "BETWEEN = ansible.module_utils.metrics.mainutil.run()\n"
                "match [1, 2]:\n"
                "    case [first, *u]:\n"
                "        AFTER = ansible.module_utils.metrics.mainutil.run()"
                " + str(u)\n"
                "assert BETWEEN == 'mainutil.run() called'\n"
                'assert AFTER == "mainutil.run() called[2]"\n'
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            main_plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # each role's plugins are rewritten in their own pass, with
            # their own recorded rewrites - like in convert_role
            rewrite_plugin_imports(main_plugin_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            # the references inside the functions whose matches
            # capture the alias name keep the qualified collection
            # module path - in all of their cases, the shadowing is
            # whole-function - and so does the reference after the
            # module-level match
            # which captures it, while the reference between the import
            # and the match, and the ones in the function which
            # captures another name, are rewritten to the alias
            pcp_push = dest_base_dir / "plugins" / "modules" / "pcp_push.py"
            self.assertEqual(
                pcp_push.read_text(),
                "import {0}\n"
                "import {0} as u\n"
                "assert u.run() == 'mainutil.run() called'\n"
                "\n"
                "\n"
                "def capture(x):\n"
                "    match x:\n"
                "        case [v]:\n"
                "            # a capture of another name does not shadow"
                " the alias\n"
                "            return {0}.run() + str(v)\n"
                "        case u:\n"
                "            # the capture pattern shadows the alias\n"
                "            return {0}.run() + str(u)\n"
                "    return {0}.run()\n"
                "\n"
                "\n"
                "def capture_as(x):\n"
                "    match x:\n"
                "        case [int(), *u]:\n"
                "            # the star capture shadows the alias\n"
                "            return {0}.run() + str(u)\n"
                "    return {0}.run()\n"
                "\n"
                "\n"
                "def capture_rest(x):\n"
                "    match x:\n"
                "        case {{'k': 1, **u}}:\n"
                "            # the rest capture shadows the alias\n"
                "            return {0}.run() + str(u)\n"
                "    return {0}.run()\n"
                "\n"
                "\n"
                "def capture_other(x):\n"
                "    match x:\n"
                "        case [v]:\n"
                "            # the capture of another name does not shadow"
                " the alias\n"
                "            return u.run() + str(v)\n"
                "    return u.run()\n"
                "\n"
                "\n"
                "assert capture(1) == 'mainutil.run() called1'\n"
                "assert capture('x') == 'mainutil.run() calledx'\n"
                "assert capture([5]) == 'mainutil.run() called5'\n"
                "assert capture_as([1, 2]) == 'mainutil.run() called[2]'\n"
                "assert capture_as([1]) == 'mainutil.run() called[]'\n"
                "assert capture_rest({{'k': 1}}) == 'mainutil.run() called{{}}'\n"
                "assert capture_rest({{'k': 1, 'a': 2}}) =="
                " \"mainutil.run() called{{'a': 2}}\"\n"
                "assert capture_other([3]) == 'mainutil.run() called3'\n"
                "assert capture_other(3) == 'mainutil.run() called'\n".format(
                    mainutil_path
                ),
            )
            pcp_pull = dest_base_dir / "plugins" / "modules" / "pcp_pull.py"
            self.assertEqual(
                pcp_pull.read_text(),
                "import {0}\n"
                "import {0} as u\n"
                "BETWEEN = u.run()\n"
                "match [1, 2]:\n"
                "    case [first, *u]:\n"
                "        AFTER = {0}.run() + str(u)\n"
                "assert BETWEEN == 'mainutil.run() called'\n"
                'assert AFTER == "mainutil.run() called[2]"\n'.format(mainutil_path),
            )
            # the plugins run - the qualified paths resolve through the
            # top-level package, and the alias resolves to the module
            # where no capture shadows it
            for plugin in (pcp_push, pcp_pull):
                result = run_plugin(plugin, dest_base_dir.parents[2])
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope_conditional(self):
        """An aliased import inside a conditional compound-statement
        line, like `if condition: import ... as alias`, does not make
        the later file references appear unconditionally in scope: the
        alias is bound only when the condition holds, and only within
        the inline suite of the statement, which ends at the end of the
        line - the references after the line are not guaranteed to be
        preceded by the import, so they keep the qualified collection
        module path, which resolves through the top-level package of
        the collection, bound by the unaliased import, the way the
        original path resolved in the source.  The inline suite may
        span several physical lines by backslash line continuations,
        like `if condition: \\<newline>    import ... as alias`, with
        the import on its own physical line: the colon of the header is
        then not on the line of the import, but the import is still
        conditionally bound only within the suite - the code after it
        at the same indentation is not part of the suite, and its
        references keep the qualified collection module path.  A local
        import on its own line inside a block still scopes to the
        block - verified by running the converted plugin with the
        conditions of the compound-statement lines not holding."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # the main role utility has a run() function
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            # the unaliased import binds the top-level collection
            # package, which the qualified references resolve through;
            # the local aliased import inside the `if True:` block
            # scopes to the block; the aliased import inside the
            # conditional compound-statement line `if COND: import ...
            # as c` binds c only when COND holds - the references after
            # the line are not guaranteed to be preceded by it
            (subrole_path / "library" / "pcp_push.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "COND = False\n"
                "\n"
                "if True:\n"
                "    import ansible.module_utils.metrics.mainutil as u\n"
                "    assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "\n"
                "assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "\n"
                "if COND: import ansible.module_utils.metrics.mainutil as c\n"
                "assert ansible.module_utils.metrics.mainutil.run() =="
                " 'mainutil.run() called'\n"
                "\n"
                # the inline suite of a compound statement whose header
                # continues onto the import's physical line by a
                # backslash: the import is conditionally bound only
                # within the suite - the return after it is not part
                # of the suite, and its reference keeps the qualified
                # path
                "def outer():\n"
                "    if COND: \\\n"
                "    import ansible.module_utils.metrics.mainutil as d\n"
                "    return ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "assert outer() == 'mainutil.run() called'\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            main_plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_plugin_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            # each role's plugins are rewritten in their own pass, with
            # their own recorded rewrites - like in convert_role
            rewrite_plugin_imports(main_plugin_files, role_path, "metrics")
            rewrite_plugin_imports(
                sub_plugin_files, subrole_path, "private_metrics_subrole_pcp"
            )
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            pcp_push = dest_base_dir / "plugins" / "modules" / "pcp_push.py"
            # the reference within the block of the local import is
            # rewritten to the alias, the references after the block
            # and after the conditional compound-statement line keep
            # the qualified collection module path
            self.assertEqual(
                pcp_push.read_text(),
                "import {0}\n"
                "COND = False\n"
                "\n"
                "if True:\n"
                "    import {0} as u\n"
                "    assert u.run() == 'mainutil.run() called'\n"
                "\n"
                "assert {0}.run() == 'mainutil.run() called'\n"
                "\n"
                "if COND: import {0} as c\n"
                "assert {0}.run() == 'mainutil.run() called'\n"
                "\n"
                "def outer():\n"
                "    if COND: \\\n"
                "    import {0} as d\n"
                "    return {0}.run()\n"
                "\n"
                "assert outer() == 'mainutil.run() called'\n".format(mainutil_path),
            )
            # the plugin runs - the conditional import did not bind its
            # alias, and the references resolve through the unaliased
            # import
            result = run_plugin(pcp_push, dest_base_dir.parents[2])
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope_rebound(self):
        """A module-level assignment which rebinds the name of the
        alias of an aliased import ends the scope of the alias: the
        references after the rebinding do not resolve to the module of
        the import anymore, so they keep the qualified collection
        module path, which resolves through the top-level package of
        the collection, bound by the unaliased import - while the
        references between the import and the rebinding are still
        rewritten to the alias.  A plugin which only uses the alias,
        with no rebinding, keeps its references rewritten to the alias
        and its import path updated."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            (role_path / "module_utils").mkdir(parents=True)
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            library = role_path / "library"
            library.mkdir(parents=True)
            # the plugin with the rebinding: the reference after it
            # keeps the qualified collection module path
            (library / "pushmod.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "import ansible.module_utils.metrics.mainutil as u\n"
                "\n"
                "BEFORE = ansible.module_utils.metrics.mainutil.run()\n"
                "MID = u.run()\n"
                "\n"
                "u = 'rebound'\n"
                "\n"
                "AFTER = ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "assert BEFORE == 'mainutil.run() called'\n"
                "assert MID == 'mainutil.run() called'\n"
                "assert AFTER == 'mainutil.run() called'\n"
                "assert u == 'rebound'\n"
                "\n"
                "def local():\n"
                "    import ansible.module_utils.metrics.mainutil as local_util\n"
                "    before = ansible.module_utils.metrics.mainutil.run()\n"
                "    names = [ansible.module_utils.metrics.mainutil.run() for local_util in [0]]\n"
                "    local_util = None\n"
                "    after = ansible.module_utils.metrics.mainutil.run()\n"
                "    assert [before, after] == names * 2\n"
                "\n"
                "local()\n"
            )
            # the plugin which only uses the alias, with no rebinding
            (library / "usealias.py").write_text(
                "import ansible.module_utils.metrics.mainutil as u\n"
                "\n"
                "assert u.run() == 'mainutil.run() called'\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(plugin_files, role_path, "metrics")
            # the references between the import and the rebinding are
            # rewritten to the alias; the reference after the
            # rebinding keeps the qualified collection module path
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "pushmod.py").read_text(),
                "import {0}\n"
                "import {0} as u\n"
                "\n"
                "BEFORE = u.run()\n"
                "MID = u.run()\n"
                "\n"
                "u = 'rebound'\n"
                "\n"
                "AFTER = {0}.run()\n"
                "\n"
                "assert BEFORE == 'mainutil.run() called'\n"
                "assert MID == 'mainutil.run() called'\n"
                "assert AFTER == 'mainutil.run() called'\n"
                "assert u == 'rebound'\n"
                "\n"
                "def local():\n"
                "    import {0} as local_util\n"
                "    before = local_util.run()\n"
                "    names = [{0}.run() for local_util in [0]]\n"
                "    local_util = None\n"
                "    after = {0}.run()\n"
                "    assert [before, after] == names * 2\n"
                "\n"
                "local()\n".format(mainutil_path),
            )
            # the plugin which only uses the alias, with no rebinding,
            # is rewritten as before - its import path is updated, and
            # its references are rewritten to the alias
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "usealias.py").read_text(),
                "import {0} as u\n"
                "\n"
                "assert u.run() == 'mainutil.run() called'\n".format(mainutil_path),
            )
            # both converted plugins run - the reference after the
            # rebinding resolves through the top-level package of the
            # collection, and the alias-only plugin through its alias
            for plugin in ("pushmod.py", "usealias.py"):
                result = run_plugin(
                    dest_base_dir / "plugins" / "modules" / plugin,
                    dest_base_dir.parents[2],
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope_walrus_comprehension(self):
        """An assignment expression - a walrus - inside a comprehension
        binds its target in the enclosing scope, unlike the iteration
        targets of the comprehension, which bind its own scope: the
        walrus of the name of the alias of an aliased import is a
        rebinding of the alias, which invalidates it from the start of
        the comprehension - the comprehension iterates, so a reference
        written before the walrus runs after it on the next iteration -
        or of the loop which contains the comprehension.  The
        references which follow keep the qualified collection module
        path; the references between the import and the rebinding are
        still rewritten to the alias; an iteration target of the
        comprehension is not a rebinding.  The walrus comprehension in
        a loop is exercised with a fresh alias of its own, so that the
        invalidation from the start of the loop is the first rebinding
        of that alias - not a consequence of an earlier rebinding of
        an alias which the loop shares.  The converted plugin runs -
        verified by executing it."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            (role_path / "module_utils").mkdir(parents=True)
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            library = role_path / "library"
            library.mkdir(parents=True)
            (library / "walrusmod.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "import ansible.module_utils.metrics.mainutil as u\n"
                "\n"
                "BEFORE = ansible.module_utils.metrics.mainutil.run()\n"
                "MID = u.run()\n"
                "\n"
                # a walrus inside a comprehension binds u in the
                # enclosing (module) scope - a rebinding of the alias
                "VALS = [(u := None) for _ in range(3)]\n"
                "\n"
                # the reference after the rebinding keeps the qualified
                # path: u is None there; the element of the next
                # comprehension runs after its condition, which rebinds
                # u on every iteration, so it keeps the qualified path
                # too
                "AFTER = ansible.module_utils.metrics.mainutil.run()\n"
                "ELEM = [ansible.module_utils.metrics.mainutil.run()\n"
                "        for _ in range(2) if (u := None) is None]\n"
                "\n"
                # the iteration target of a comprehension binds its own
                # scope only - not a rebinding of the enclosing scope
                "SHADOW = [u for u in range(2)]\n"
                "AFTER2 = ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                # a walrus comprehension inside a loop invalidates the
                # alias from the start of the loop - a fresh alias of
                # its own, imported for this section alone, whose first
                # rebinding the comprehension is: the reference before
                # it in the body of the loop runs again on the next
                # iteration, after the rebinding, and the reference
                # after the loop runs after the rebinding of the last
                # iteration
                "import ansible.module_utils.metrics.mainutil as w\n"
                "MIDW = ansible.module_utils.metrics.mainutil.run()\n"
                "LOOPW = []\n"
                "for i in range(2):\n"
                "    LOOPW.append(ansible.module_utils.metrics.mainutil.run())\n"
                "    _ = [(w := None) for _ in range(1)]\n"
                "AFTERW = ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "assert BEFORE == 'mainutil.run() called'\n"
                "assert MID == 'mainutil.run() called'\n"
                "assert VALS == [None, None, None]\n"
                "assert AFTER == 'mainutil.run() called'\n"
                "assert ELEM == ['mainutil.run() called', "
                "'mainutil.run() called']\n"
                "assert SHADOW == [0, 1]\n"
                "assert AFTER2 == 'mainutil.run() called'\n"
                "assert MIDW == 'mainutil.run() called'\n"
                "assert LOOPW == ['mainutil.run() called', "
                "'mainutil.run() called']\n"
                "assert AFTERW == 'mainutil.run() called'\n"
                "assert u is None\n"
                "assert w is None\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(plugin_files, role_path, "metrics")
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            # the references between the import and the rebinding are
            # rewritten to the alias; the references from the walrus
            # comprehension on - including the references inside it
            # which run after the walrus, and the reference before it
            # in the body of the loop, which is the first rebinding of
            # the fresh alias of the loop - keep the qualified
            # collection module path; the iteration target of a
            # comprehension is not a rebinding: the references which
            # follow it are still rewritten to the alias
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "walrusmod.py").read_text(),
                "import {0}\n"
                "import {0} as u\n"
                "\n"
                "BEFORE = u.run()\n"
                "MID = u.run()\n"
                "\n"
                "VALS = [(u := None) for _ in range(3)]\n"
                "\n"
                "AFTER = {0}.run()\n"
                "ELEM = [{0}.run()\n"
                "        for _ in range(2) if (u := None) is None]\n"
                "\n"
                "SHADOW = [u for u in range(2)]\n"
                "AFTER2 = {0}.run()\n"
                "\n"
                "import {0} as w\n"
                "MIDW = w.run()\n"
                "LOOPW = []\n"
                "for i in range(2):\n"
                "    LOOPW.append({0}.run())\n"
                "    _ = [(w := None) for _ in range(1)]\n"
                "AFTERW = {0}.run()\n"
                "\n"
                "assert BEFORE == 'mainutil.run() called'\n"
                "assert MID == 'mainutil.run() called'\n"
                "assert VALS == [None, None, None]\n"
                "assert AFTER == 'mainutil.run() called'\n"
                "assert ELEM == ['mainutil.run() called', "
                "'mainutil.run() called']\n"
                "assert SHADOW == [0, 1]\n"
                "assert AFTER2 == 'mainutil.run() called'\n"
                "assert MIDW == 'mainutil.run() called'\n"
                "assert LOOPW == ['mainutil.run() called', "
                "'mainutil.run() called']\n"
                "assert AFTERW == 'mainutil.run() called'\n"
                "assert u is None\n"
                "assert w is None\n".format(mainutil_path),
            )
            # the converted plugin runs - the alias references before
            # the rebinding resolve through the alias, the qualified
            # references after it through the top-level collection
            # package
            result = run_plugin(
                dest_base_dir / "plugins" / "modules" / "walrusmod.py",
                dest_base_dir.parents[2],
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rewrite_plugin_imports_alias_scope_deferred_rebind(self):
        """The body of a function which is defined before a rebinding
        of the alias of an aliased import keeps the qualified
        collection module path: the body runs when the function is
        invoked, which may be after the rebinding - the alias does not
        hold the module of the import anymore then, so a reference
        rewritten to the alias would not resolve to the module.  The
        same holds for the body of a lambda and for the bodies of the
        methods of a class defined before the rebinding, while the
        class body itself executes at the definition of the class, and
        the signature of a deferred function - here its default
        argument - is evaluated at its definition, both before the
        rebinding: those references are still rewritten to the alias,
        like the immediate module-level references which execute
        before the rebinding.  The deferred function is invoked after
        the rebinding, and the converted plugin runs - verified by
        executing it."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            (role_path / "module_utils").mkdir(parents=True)
            (role_path / "module_utils" / "mainutil.py").write_text(
                "def run():\n    return 'mainutil.run() called'\n"
            )
            library = role_path / "library"
            library.mkdir(parents=True)
            # the default argument of the deferred function is evaluated
            # at its definition, before the rebinding; the function body,
            # the lambda body and the method body are invoked after the
            # rebinding; the class body is executed at the definition of
            # the class, before the rebinding
            (library / "pushmod.py").write_text(
                "import ansible.module_utils.metrics.mainutil\n"
                "import ansible.module_utils.metrics.mainutil as u\n"
                "\n"
                "def deferred(default=u.run()):\n"
                "    return ansible.module_utils.metrics.mainutil.run()"
                " + ':' + default\n"
                "\n"
                "DEFERRED_LAMBDA = lambda:"
                " ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "class Klass:\n"
                "    attr = u.run()\n"
                "\n"
                "    def method(self):\n"
                "        return ansible.module_utils.metrics.mainutil.run()\n"
                "\n"
                "BEFORE = u.run()\n"
                "u = 'rebound'\n"
                "\n"
                "assert BEFORE == 'mainutil.run() called'\n"
                "assert deferred() == 'mainutil.run() called:"
                "mainutil.run() called'\n"
                "assert DEFERRED_LAMBDA() == 'mainutil.run() called'\n"
                "assert Klass.attr == 'mainutil.run() called'\n"
                "assert Klass().method() == 'mainutil.run() called'\n"
                "assert u == 'rebound'\n"
            )
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(plugin_files, role_path, "metrics")
            mainutil_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil".format(namespace, collection_name)
            )
            # the deferred bodies keep the qualified collection module
            # path; the default argument, the class body and the
            # immediate module-level reference before the rebinding are
            # rewritten to the alias
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "pushmod.py").read_text(),
                "import {0}\n"
                "import {0} as u\n"
                "\n"
                "def deferred(default=u.run()):\n"
                "    return {0}.run() + ':' + default\n"
                "\n"
                "DEFERRED_LAMBDA = lambda: {0}.run()\n"
                "\n"
                "class Klass:\n"
                "    attr = u.run()\n"
                "\n"
                "    def method(self):\n"
                "        return {0}.run()\n"
                "\n"
                "BEFORE = u.run()\n"
                "u = 'rebound'\n"
                "\n"
                "assert BEFORE == 'mainutil.run() called'\n"
                "assert deferred() == 'mainutil.run() called:"
                "mainutil.run() called'\n"
                "assert DEFERRED_LAMBDA() == 'mainutil.run() called'\n"
                "assert Klass.attr == 'mainutil.run() called'\n"
                "assert Klass().method() == 'mainutil.run() called'\n"
                "assert u == 'rebound'\n".format(mainutil_path),
            )
            # the plugin runs - the deferred bodies are invoked after
            # the rebinding, and they resolve through the top-level
            # package of the collection
            result = run_plugin(
                dest_base_dir / "plugins" / "modules" / "pushmod.py",
                dest_base_dir.parents[2],
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_child_interpreter_assertions_enabled(self):
        """The shared launcher keeps assertions enabled under PYTHONOPTIMIZE."""
        with tempfile.TemporaryDirectory() as tmpdir:
            plugin = Path(tmpdir) / "plugin.py"
            plugin.write_text("assert False, 'converted plugin assertion sentinel'\n")
            with patch.dict(os.environ, {"PYTHONOPTIMIZE": "1"}):
                result = run_plugin(plugin, tmpdir)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(
                result.stderr.splitlines()[-1],
                "AssertionError: converted plugin assertion sentinel",
            )

    def test_rewrite_plugin_imports_module_name_boundaries(self):
        """The references to the original module path are rewritten for
        the complete module name only: a longer identifier which
        continues with an identifier character, like the underscore in
        util0_extra, is a different module and is not rewritten through
        the prefix util0, while a dot after the module name, like in
        util0.run(), references an attribute of the module and is
        rewritten."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / "metrics"
            library = role_path / "library"
            library.mkdir(parents=True)
            (library / "mod0.py").write_text("import ansible.module_utils.util0\n")
            # mod1.py is processed after mod0.py, so its references are
            # rewritten using the rewrite recorded for the import in
            # mod0.py: util0_extra is not a utility of the role - the
            # reference to it must be left unchanged - while run() is an
            # attribute of util0 - the reference to it is rewritten
            (library / "mod1.py").write_text(
                "ansible.module_utils.util0_extra.hello()\n"
                "ansible.module_utils.util0.run()\n"
                "MODPATH_EXTRA = 'ansible.module_utils.util0_extra'\n"
            )
            module_utils = role_path / "module_utils"
            module_utils.mkdir()
            (module_utils / "util0.py").write_text("# util0\n")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            copied_plugins = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(plugin_files, role_path, "metrics")
            coll_path = (
                "ansible_collections.{0}.{1}.plugins.module_utils.metrics.util0".format(
                    namespace, collection_name
                )
            )
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "mod0.py").read_text(),
                "import {0}\n".format(coll_path),
            )
            # the reference to the attribute of the module is rewritten,
            # the reference to the longer module name is not
            self.assertEqual(
                (dest_base_dir / "plugins" / "modules" / "mod1.py").read_text(),
                "ansible.module_utils.util0_extra.hello()\n"
                "{0}.run()\n"
                "MODPATH_EXTRA = 'ansible.module_utils.util0_extra'\n".format(
                    coll_path
                ),
            )

    def test_rewrite_plugin_imports_shared(self):
        """A plugin with the same content in the main role and in a
        sub-role is shared - but the import rewriting is role-dependent,
        because the module_utils of each role are relocated to a
        role-specific directory of the collection: when the converted
        contents differ, the conflict is reported and the version of the
        first role is kept - a plugin with a single name cannot have
        several destinations in the collection.  When the converted
        contents are the same, the shared destination is accepted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # each role has its own myutil - they are relocated to different
            # role-specific directories of the collection
            (role_path / "module_utils" / "myutil.py").write_text("# main util\n")
            (subrole_path / "module_utils" / "myutil.py").write_text("# sub util\n")
            # a module with the same content in both roles, importing the
            # module_utils of the role - the converted contents differ
            for path in (role_path, subrole_path):
                (path / "library" / "sharedmod.py").write_text(
                    "import ansible.module_utils.myutil\n"
                )
            # a module with the same content in both roles, without any
            # module_utils import - the converted contents are the same
            for path in (role_path, subrole_path):
                (path / "library" / "plainmod.py").write_text("# plain module\n")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            # config must be set before the rewriting - the original
            # content of a plugin shared by several roles is recorded by
            # the rewriting, keyed by the resolved target of the file -
            # see _plugin_file_key
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            copied_plugins = {}
            shared_content = {}
            plugin_roles = {}
            main_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(
                main_files, role_path, "metrics", shared_content, plugin_roles
            )
            with self.assertLogs(level="ERROR") as cm:
                rewrite_plugin_imports(
                    sub_files,
                    subrole_path,
                    "private_metrics_subrole_pcp",
                    shared_content,
                    plugin_roles,
                )
            # the conflict is reported for the module whose converted
            # content differs, and the version of the main role is kept
            self.assertTrue(
                any(
                    "sharedmod.py" in msg
                    and "private_metrics_subrole_pcp" in msg
                    and "metrics" in msg
                    for msg in cm.output
                ),
                cm.output,
            )
            # no conflict is reported for the module whose converted content
            # is the same
            self.assertFalse(any("plainmod" in msg for msg in cm.output), cm.output)
            modules_dir = dest_base_dir / "plugins" / "modules"
            self.assertEqual(
                (modules_dir / "sharedmod.py").read_text(),
                "import ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.myutil\n".format(namespace, collection_name),
            )
            self.assertEqual(
                (modules_dir / "plainmod.py").read_text(), "# plain module\n"
            )
            # the module_utils of both roles are present in their
            # role-specific directories
            self.assertTrue((module_utils_dir / "metrics" / "myutil.py").is_file())
            self.assertTrue(
                (
                    module_utils_dir / "private_metrics_subrole_pcp" / "myutil.py"
                ).is_file()
            )

    def test_rewrite_plugin_imports_shared_symlink(self):
        """A plugin shared by the main role and a sub-role, and reached
        both through a symlink and through the target of the symlink,
        keeps one ownership record, keyed by the resolved target of the
        file: the conflict between the role-dependent conversions of the
        two roles is detected before the file is written, so that
        processing the symlink of the second role does not overwrite the
        target, which is shared with the first role, with a mix of the
        conversions of the two roles."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # each role has its own myutil - they are relocated to
            # different role-specific directories of the collection
            (role_path / "module_utils" / "myutil.py").write_text("# main util\n")
            (subrole_path / "module_utils" / "myutil.py").write_text("# sub util\n")
            # subonly is provided by the sub-role only
            (subrole_path / "module_utils" / "subonly.py").write_text("# subonly\n")
            # a utility of a sub-directory of module_utils, with the same
            # content in both roles - the sub-directories are shared by
            # the roles in the collection - importing a utility of each
            # role and a utility of the sub-role only, so that the
            # conversions of the two roles differ
            x_content = (
                "import ansible.module_utils.myutil\n"
                "import ansible.module_utils.subonly\n"
            )
            for path in (role_path, subrole_path):
                (path / "module_utils" / "subdir").mkdir()
                (path / "module_utils" / "subdir" / "x.py").write_text(x_content)
                # a symlink to the utility of the sub-directory - it is
                # relocated under the role-specific directory of the
                # collection, with its target rewritten to the shared
                # sub-directory file - see _relocated_link_target
                (path / "module_utils" / "util0.py").symlink_to("subdir/x.py")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            # config must be set before the rewriting - see _plugin_file_key
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            copied_plugins = {}
            shared_content = {}
            plugin_roles = {}
            main_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            sub_files = convert_role_plugins(
                subrole_path,
                dest_base_dir,
                "private_metrics_subrole_pcp",
                copied_plugins,
            )
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(
                main_files, role_path, "metrics", shared_content, plugin_roles
            )
            x = module_utils_dir / "subdir" / "x.py"
            expected_metrics = (
                "import ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.myutil\nimport ansible.module_utils.subonly\n".format(
                    namespace, collection_name
                )
            )
            # the conversion of the main role was written through its
            # symlink to the shared target
            self.assertEqual(x.read_text(), expected_metrics)
            with self.assertLogs(level="ERROR") as cm:
                rewrite_plugin_imports(
                    sub_files,
                    subrole_path,
                    "private_metrics_subrole_pcp",
                    shared_content,
                    plugin_roles,
                )
            # the conflict is reported exactly once - the symlink and its
            # target are two entry points for the same file, which is
            # processed only once for the sub-role
            conflicts = [
                msg
                for msg in cm.output
                if "are rewritten differently" in msg
                and "metrics" in msg
                and "private_metrics_subrole_pcp" in msg
            ]
            self.assertEqual(len(conflicts), 1, cm.output)
            # the version of the main role is kept - the conversions of
            # the sub-role did not leak into the shared target through
            # its symlink
            self.assertEqual(x.read_text(), expected_metrics)
            self.assertNotIn("private_metrics_subrole_pcp.", x.read_text())
            # the symlink of the sub-role still points to the shared
            # target, which holds the conversion of the main role
            util0 = module_utils_dir / "private_metrics_subrole_pcp" / "util0.py"
            self.assertTrue(util0.is_symlink())
            self.assertTrue(util0.exists())
            self.assertEqual(util0.read_text(), expected_metrics)
            # the original content of the shared file was recorded by its
            # resolved target, so that the conversion of each role is
            # computed from it
            self.assertIn(Path(os.path.realpath(x)), shared_content)
            self.assertEqual(
                shared_content[Path(os.path.realpath(x))], x_content.encode()
            )

    def test_rewrite_plugin_imports_external_symlink(self):
        """A plugin of the role which is a link to a file outside the
        plugin directories of the roles of the conversion - e.g. a
        filter plugin linked to a file outside the role - is copied as
        the real file it points at, so that the collection holds no
        link which points outside it - see _resolved_plugin_link: the
        import rewriting processes it like any other plugin of the
        role, and the file the link points to is not modified.  A
        symlink whose target is inside the collection is written
        through, and the link and its target stay together."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path, subrole_path = self.create_plugin_test_tree(top)
            # a file outside the role and outside the collection
            external = top / "shared" / "external_filter.py"
            external.parent.mkdir()
            external.write_text("import ansible.module_utils.mainutil\n")
            # a filter plugin which is a symlink to the external file
            (role_path / "filter_plugins" / "myfilter.py").symlink_to(external)
            # a utility which imports another utility, and a symlink to
            # it - the link target is relocated inside the collection
            (role_path / "module_utils" / "util0.py").write_text(
                "import ansible.module_utils.mainutil\n"
            )
            (role_path / "module_utils" / "aaa_link.py").symlink_to("util0.py")
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_base_dir.mkdir(parents=True)
            module_utils_dir = dest_base_dir / "plugins" / "module_utils"
            # config must be set before the rewriting - see _plugin_file_key
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = module_utils_dir
            copied_plugins = {}
            shared_content = {}
            plugin_roles = {}
            plugin_files = convert_role_plugins(
                role_path, dest_base_dir, "metrics", copied_plugins
            )
            # the link is copied as the real file it points at, with
            # its original content
            myfilter = dest_base_dir / "plugins" / "filter" / "myfilter.py"
            self.assertFalse(myfilter.is_symlink())
            self.assertEqual(
                myfilter.read_text(), "import ansible.module_utils.mainutil\n"
            )
            config["module_utils"] = gather_module_utils_parts(module_utils_dir)
            config["additional_rewrites"] = []
            rewrite_plugin_imports(
                plugin_files,
                role_path,
                "metrics",
                shared_content,
                plugin_roles,
            )
            # the file the link points to is not modified
            self.assertEqual(
                external.read_text(), "import ansible.module_utils.mainutil\n"
            )
            # the plugin in the collection is a regular file with the
            # rewritten content
            self.assertEqual(
                myfilter.read_text(),
                "import ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil\n".format(namespace, collection_name),
            )
            # the symlink whose target is inside the collection is kept,
            # and its target was rewritten through the link
            aaa_link = module_utils_dir / "metrics" / "aaa_link.py"
            self.assertTrue(aaa_link.is_symlink())
            self.assertTrue(aaa_link.exists())
            self.assertEqual(
                (module_utils_dir / "metrics" / "util0.py").read_text(),
                "import ansible_collections.{0}.{1}.plugins.module_utils."
                "metrics.mainutil\n".format(namespace, collection_name),
            )
            self.assertEqual(
                aaa_link.read_text(),
                (module_utils_dir / "metrics" / "util0.py").read_text(),
            )

    def test_write_plugin_bytes_external_symlink(self):
        """A plugin file of the collection which is a symlink whose
        target is outside the collection - e.g. one left over from a
        previous conversion of the collection, which points into the
        source checkout, from before the copy of the plugins began to
        copy a plugin link whose target is outside the plugin
        directories of the roles as the real file it points at - see
        _resolved_plugin_link - is not written through: that would
        modify the file it points to, outside the collection.  The link
        is replaced with a regular file holding the written content,
        and the file it pointed to is left untouched.  A symlink whose
        target is inside the collection is written through, and the
        link and its target stay together."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            # a file outside the collection, and a plugin file of the
            # collection which is a link to it
            external = top / "shared" / "external.py"
            external.parent.mkdir()
            external.write_text("EXTERNAL\n")
            plugins = dest_base_dir / "plugins" / "filter"
            plugins.mkdir(parents=True)
            outside = plugins / "outside.py"
            outside.symlink_to(external)
            # a plugin file of the collection which is a link to
            # another plugin file of the collection
            inside_target = plugins / "inside_target.py"
            inside_target.write_text("OLD\n")
            inside = plugins / "inside.py"
            inside.symlink_to("inside_target.py")
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["dest_path"] = dest_base_dir
            with self.assertLogs(level="WARNING") as cm:
                _write_plugin_bytes(outside, b"NEW\n")
                _write_plugin_bytes(inside, b"NEW\n")
            # the link which points outside the collection is reported
            self.assertTrue(
                any(
                    "points outside the collection" in msg and "outside.py" in msg
                    for msg in cm.output
                ),
                cm.output,
            )
            # it is replaced with a regular file holding the written
            # content, and the file it pointed to is left untouched
            self.assertFalse(outside.is_symlink())
            self.assertEqual(outside.read_text(), "NEW\n")
            self.assertEqual(external.read_text(), "EXTERNAL\n")
            # the link which points inside the collection is written
            # through - the link and its target stay together
            self.assertTrue(inside.is_symlink())
            self.assertEqual(inside.read_text(), "NEW\n")
            self.assertEqual(inside_target.read_text(), "NEW\n")

    def create_test_tree(self, top, template, params, ext, is_vertical=True):
        path = top
        for n in range(len(params)):
            if is_vertical:
                path /= "sub" + str(n)
            path.mkdir(parents=True, exist_ok=True)
            filename = "test" + str(n) + ext
            filepath = path / filename
            content = template.format(
                params[n]["keyword"],
                params[n]["role_or_task_name"],
                params[n]["task_subkey"],
                params[n]["task_value"],
                params[n]["task_delim"],
                params[n]["task_subvalue"],
            )
            with open(filepath, "w") as f:
                f.write(content)

    def check_test_tree(self, top, template, params, ext, is_vertical=True):
        path = top
        for n in range(len(params)):
            if is_vertical:
                path /= "sub" + str(n)
            filename = "test" + str(n) + ext
            filepath = path / filename
            content = template.format(
                params[n]["keyword"],
                params[n]["role_or_task_name"],
                params[n]["task_subkey"],
                params[n]["task_value"],
                params[n]["task_delim"],
                params[n]["task_subvalue"],
            )
            with open(filepath) as f:
                s = f.read()
            self.assertEqual(content.rstrip(), s.rstrip())

    def create_test_link(self, path, link, target, is_target):
        path.mkdir(parents=True, exist_ok=True)
        (path / link).symlink_to(target, target_is_directory=is_target)

    def check_test_link(self, path, exists):
        self.assertEqual(path.exists(), exists)

    def test_file_replace(self):
        """test file_replace"""

        tmpdir = tempfile.TemporaryDirectory()
        pre_params = [
            {
                "keyword": "roles",
                "role_or_task_name": "linux-system-roles." + rolename,
                "task_subkey": "",
                "task_value": "",
                "task_delim": "",
                "task_subvalue": "",
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "import_role:",
                "task_subkey": "name:",
                "task_value": "linux-system-roles",
                "task_delim": ".",
                "task_subvalue": rolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": "linux-system-roles",
                "task_delim": ".",
                "task_subvalue": rolename,
            },
        ]
        post_params = [
            {
                "keyword": "roles",
                "role_or_task_name": prefix + "." + rolename,
                "task_subkey": "",
                "task_value": "",
                "task_delim": "",
                "task_subvalue": "",
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "import_role:",
                "task_subkey": "name:",
                "task_value": prefix,
                "task_delim": ".",
                "task_subvalue": rolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": prefix,
                "task_delim": ".",
                "task_subvalue": rolename,
            },
        ]
        self.create_test_tree(Path(tmpdir.name), test_yaml_str, pre_params, ".yml")
        file_replace(
            Path(tmpdir.name),
            pre_params[1]["task_value"] + "." + pre_params[1]["task_subvalue"],
            prefixdot + pre_params[1]["task_subvalue"],
            ["*.yml"],
        )
        self.check_test_tree(Path(tmpdir.name), test_yaml_str, post_params, ".yml")

    def test_copy_tree_with_replace(self):
        """test copy_tree_with_replace"""

        pre_params = [
            {
                "keyword": "roles",
                "role_or_task_name": "linux-system-roles." + rolename,
                "task_subkey": "",
                "task_value": "",
                "task_delim": "",
                "task_subvalue": "",
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "import_role:",
                "task_subkey": "name:",
                "task_value": "linux-system-roles",
                "task_delim": ".",
                "task_subvalue": rolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": "linux-system-roles",
                "task_delim": ".",
                "task_subvalue": rolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": '"{{ role_path }}/roles',
                "task_delim": "/",
                "task_subvalue": '__subrole_with__"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": '"{{ role_path }}/roles',
                "task_delim": "/",
                "task_subvalue": 'subrole_no__"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_tasks:",
                "task_subkey": "-",
                "task_value": '"{{ role_path }}/roles/subrole/tasks',
                "task_delim": "/",
                "task_subvalue": 'mytask.yml"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_vars:",
                "task_subkey": "-",
                "task_value": '"{{ role_path }}/roles/subrole/vars',
                "task_delim": "/",
                "task_subvalue": 'myvar.yml"',
            },
        ]
        post_params = [
            {
                "keyword": "roles",
                "role_or_task_name": prefix + "." + rolename,
                "task_subkey": "",
                "task_value": "",
                "task_delim": "",
                "task_subvalue": "",
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "import_role:",
                "task_subkey": "name:",
                "task_value": prefix,
                "task_delim": ".",
                "task_subvalue": rolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": prefix,
                "task_delim": ".",
                "task_subvalue": rolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": '"' + prefix,
                "task_delim": ".",
                "task_subvalue": '__subrole_with__"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": '"' + prefix,
                "task_delim": ".",
                "task_subvalue": 'subrole_no__"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_tasks:",
                "task_subkey": "-",
                "task_value": '"{{ role_path }}/roles/subrole/tasks',
                "task_delim": "/",
                "task_subvalue": 'mytask.yml"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_vars:",
                "task_subkey": "-",
                "task_value": '"{{ role_path }}/roles/subrole/vars',
                "task_delim": "/",
                "task_subvalue": 'myvar.yml"',
            },
        ]
        MYTUPLE = ("tasks",)
        tmpdir = tempfile.TemporaryDirectory()
        role_path = Path(tmpdir.name) / "linux-system-roles" / rolename
        coll_path = (
            Path(dest_path) / "ansible_collections" / namespace / collection_name
        )
        self.create_test_tree(
            role_path / "tasks", test_yaml_str, pre_params, ".yml", is_vertical=False
        )

        transformer_args = {
            "namespace": namespace,
            "collection": collection_name,
            "prefix": prefixdot,
            "subrole_prefix": "",
            "replace_dot": "_",
            "role_modules": set(),
            "src_owner": "linux-system-roles",
            "top_dir": dest_path,
            "extra_mapping_src_owner": [],
            "extra_mapping_src_role": [],
            "extra_mapping_dest_prefix": [],
            "extra_mapping_dest_role": [],
        }
        copy_tree_with_replace(
            role_path,
            coll_path,
            rolename,
            rolename,
            MYTUPLE,
            transformer_args,
            isrole=True,
        )
        test_path = coll_path / "roles" / rolename / "tasks"
        self.check_test_tree(
            test_path, test_yaml_str, post_params, ".yml", is_vertical=False
        )
        shutil.rmtree(coll_path)

    def test_copy_tree_with_replace_with_newrolename(self):
        """test copy_tree_with_replace"""

        pre_params = [
            {
                "keyword": "roles",
                "role_or_task_name": "linux-system-roles." + rolename,
                "task_subkey": "",
                "task_value": "",
                "task_delim": "",
                "task_subvalue": "",
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "import_role:",
                "task_subkey": "name:",
                "task_value": "linux-system-roles",
                "task_delim": ".",
                "task_subvalue": rolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": "linux-system-roles",
                "task_delim": ".",
                "task_subvalue": rolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": '"{{ role_path }}/roles',
                "task_delim": "/",
                "task_subvalue": '__subrole_with__"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": '"{{ role_path }}/roles',
                "task_delim": "/",
                "task_subvalue": 'subrole_no__"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_tasks:",
                "task_subkey": "-",
                "task_value": '"{{ role_path }}/roles/subrole/tasks',
                "task_delim": "/",
                "task_subvalue": 'mytask.yml"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_vars:",
                "task_subkey": "-",
                "task_value": '"{{ role_path }}/roles/subrole/vars',
                "task_delim": "/",
                "task_subvalue": 'myvar.yml"',
            },
        ]
        post_params = [
            {
                "keyword": "roles",
                "role_or_task_name": prefix + "." + newrolename,
                "task_subkey": "",
                "task_value": "",
                "task_delim": "",
                "task_subvalue": "",
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "import_role:",
                "task_subkey": "name:",
                "task_value": prefix,
                "task_delim": ".",
                "task_subvalue": newrolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": prefix,
                "task_delim": ".",
                "task_subvalue": newrolename,
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": '"' + prefix,
                "task_delim": ".",
                "task_subvalue": '__subrole_with__"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": '"' + prefix,
                "task_delim": ".",
                "task_subvalue": 'subrole_no__"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_tasks:",
                "task_subkey": "-",
                "task_value": '"{{ role_path }}/roles/subrole/tasks',
                "task_delim": "/",
                "task_subvalue": 'mytask.yml"',
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_vars:",
                "task_subkey": "-",
                "task_value": '"{{ role_path }}/roles/subrole/vars',
                "task_delim": "/",
                "task_subvalue": 'myvar.yml"',
            },
        ]
        MYTUPLE = ("tasks",)
        tmpdir = tempfile.TemporaryDirectory()
        role_path = Path(tmpdir.name) / "linux-system-roles" / rolename
        coll_path = (
            Path(dest_path) / "ansible_collections" / namespace / collection_name
        )
        self.create_test_tree(
            role_path / "tasks", test_yaml_str, pre_params, ".yml", is_vertical=False
        )
        transformer_args = {
            "namespace": namespace,
            "collection": collection_name,
            "prefix": prefixdot,
            "subrole_prefix": "",
            "replace_dot": "_",
            "role_modules": set(),
            "src_owner": "linux-system-roles",
            "top_dir": dest_path,
            "extra_mapping_src_owner": [],
            "extra_mapping_src_role": [],
            "extra_mapping_dest_prefix": [],
            "extra_mapping_dest_role": [],
        }
        copy_tree_with_replace(
            role_path,
            coll_path,
            rolename,
            newrolename,
            MYTUPLE,
            transformer_args,
            isrole=True,
        )
        test_path = coll_path / "roles" / newrolename / "tasks"
        self.check_test_tree(
            test_path, test_yaml_str, post_params, ".yml", is_vertical=False
        )
        shutil.rmtree(coll_path)

    def test_copy_tree_with_replace_extra_mapping(self):
        """test copy_tree_with_replace with extra_mapping"""

        pre_params = [
            {
                "keyword": "roles",
                "role_or_task_name": "linux-system-roles." + otherroles[0],
                "task_subkey": "",
                "task_value": "",
                "task_delim": "",
                "task_subvalue": "",
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "import_role:",
                "task_subkey": "name:",
                "task_value": "linux-system-roles",
                "task_delim": ".",
                "task_subvalue": otherroles[1],
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": "linux-system-roles",
                "task_delim": ".",
                "task_subvalue": otherroles[2],
            },
        ]
        post_params = [
            {
                "keyword": "roles",
                "role_or_task_name": otherprefix + "." + newotherroles[0],
                "task_subkey": "",
                "task_value": "",
                "task_delim": "",
                "task_subvalue": "",
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "import_role:",
                "task_subkey": "name:",
                "task_value": otherprefix,
                "task_delim": ".",
                "task_subvalue": newotherroles[1],
            },
            {
                "keyword": "tasks",
                "role_or_task_name": "include_role:",
                "task_subkey": "name:",
                "task_value": prefix,
                "task_delim": ".",
                "task_subvalue": newotherroles[2],
            },
        ]
        MYTUPLE = ("tasks",)
        tmpdir = tempfile.TemporaryDirectory()
        role_path = Path(tmpdir.name) / "linux-system-roles" / rolename
        coll_path = (
            Path(dest_path) / "ansible_collections" / namespace / collection_name
        )
        self.create_test_tree(
            role_path / "tasks", test_yaml_str, pre_params, ".yml", is_vertical=False
        )
        transformer_args = {
            "namespace": namespace,
            "collection": collection_name,
            "prefix": prefixdot,
            "subrole_prefix": "",
            "replace_dot": "_",
            "role_modules": set(),
            "src_owner": "linux-system-roles",
            "top_dir": dest_path,
            "extra_mapping_src_owner": [
                "linux-system-roles",
                "linux-system-roles",
                None,
            ],
            "extra_mapping_src_role": [
                otherroles[0],
                otherroles[1],
                otherroles[2],
            ],
            "extra_mapping_dest_prefix": [otherprefixdot, otherprefixdot, None],
            "extra_mapping_dest_role": [
                newotherroles[0],
                newotherroles[1],
                newotherroles[2],
            ],
        }
        copy_tree_with_replace(
            role_path,
            coll_path,
            rolename,
            rolename,
            MYTUPLE,
            transformer_args,
            isrole=True,
        )
        test_path = coll_path / "roles" / rolename / "tasks"
        print(coll_path)
        self.check_test_tree(
            test_path, test_yaml_str, post_params, ".yml", is_vertical=False
        )
        shutil.rmtree(coll_path)

    def test_gather_module_utils_parts_roles(self):
        """A shared package can occupy the same directory as a role's flat utilities."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            dest = top / "collection"
            provider = top / "provider"
            consumer = top / "consumer"
            package = provider / "module_utils" / "consumer"
            package.mkdir(parents=True)
            (package / "__init__.py").touch()
            (package / "sharedutil.py").touch()
            (consumer / "module_utils").mkdir(parents=True)
            (consumer / "module_utils" / "util0.py").touch()
            copied = {}
            owners = {}
            for role in (provider, consumer):
                convert_role_plugins(
                    role, dest, role.name, copied, flat_utility_owners=owners
                )

            utilities = dest / "plugins" / "module_utils"
            inventory = gather_module_utils_parts(utilities, owners)
            self.assertEqual(
                sorted(inventory),
                [[b"consumer"], [b"consumer", b"sharedutil"], [b"consumer", b"util0"]],
            )
            self.assertIsNone(inventory.owner([b"consumer"]))
            self.assertIsNone(inventory.owner([b"consumer", b"sharedutil"]))
            self.assertEqual(inventory.owner([b"consumer", b"util0"]), b"consumer")

    def test_import_replace(self):
        module_names = ["util0", "util1"]
        src_module_utils = []
        src_module_dir_core = Path(src_path) / rolename / "module_utils"
        src_module_dir_core.mkdir(parents=True, exist_ok=True)
        for mn in module_names:
            _src_module_util = src_module_dir_core / (mn + ".py")
            _src_module_util.touch(exist_ok=True)
            src_module_utils.append(_src_module_util)
        dest_base_dir = (
            Path(dest_path) / "ansible_collections" / namespace / collection_name
        )
        dest_module_dir_core = dest_base_dir / "plugins" / "module_utils"
        dest_module_dir_core.mkdir(parents=True, exist_ok=True)
        dest_module_utils = []
        for mn in module_names:
            # the flat utility files of the role are relocated to its
            # role-specific directory of the collection
            _dest_module_util = dest_module_dir_core / rolename / (mn + ".py")
            _dest_module_util.parent.mkdir(parents=True, exist_ok=True)
            _dest_module_util.touch(exist_ok=True)
            dest_module_utils.append(_dest_module_util)
        input = bytes(
            "import os\n"
            # a comma-separated import: only the ansible.module_utils
            # clause is resolved, the plain modules are left unchanged,
            # and the alias is preserved
            "import os, ansible.module_utils.{0} as myutil\n"
            "import ansible.module_utils.{0}, re  # noqa:E501\n"
            "import ansible.module_utils.{1} as local1  # noqa:E501\n"
            # a multiline import, spread over several lines by backslash
            # line continuations - parsed as one complete statement
            "import sys, \\\n" "    ansible.module_utils.{1} as u2\n" "import re\n"
            # the keyword and the module name may be separated by any
            # horizontal whitespace, including tabs
            "import\tansible.module_utils.{0} as tabalias\n"
            "import\tre, ansible.module_utils.{1}\n".format(
                module_names[0], module_names[1]
            ),
            "utf-8",
        )
        expected = bytes(
            "import os\n"
            "import os, ansible_collections.{0}.{1}.plugins.module_utils.{2}.{3} as myutil\n"
            "import ansible_collections.{0}.{1}.plugins.module_utils.{2}.{3}, re  # noqa:E501\n"
            "import ansible_collections.{0}.{1}.plugins.module_utils.{2}.{4} as local1  # noqa:E501\n"
            "import sys, ansible_collections.{0}.{1}.plugins.module_utils.{2}.{4} as u2\n"
            "import re\n"
            "import ansible_collections.{0}.{1}.plugins.module_utils.{2}.{3} as tabalias\n"
            "import re, ansible_collections.{0}.{1}.plugins.module_utils.{2}.{4}\n".format(
                namespace, collection_name, rolename, module_names[0], module_names[1]
            ),
            "utf-8",
        )
        config["namespace"] = namespace
        config["collection"] = collection_name
        config["role"] = rolename
        config["src_path"] = Path(src_path) / rolename
        config["dest_path"] = dest_base_dir
        config["module_utils_dir"] = dest_module_dir_core
        config["module_utils"] = [
            [bytes(rolename, "utf-8"), b"util0"],
            [bytes(rolename, "utf-8"), b"util1"],
        ]
        config["additional_rewrites"] = []
        config["alias_rewrites"] = []
        output = IMPORT_RE.sub(import_replace, input)
        self.assertEqual(output, expected)
        # the explicitly aliased imports recorded their alias rewrites -
        # including the ones in the comma-separated and the multiline
        # imports - the references to their modules within the scope of
        # each alias are rewritten to the alias - see _rewrite_alias_scope
        coll_util1 = bytes(
            "ansible_collections.{0}.{1}.plugins.module_utils."
            "{2}.util1".format(namespace, collection_name, rolename),
            "utf-8",
        )
        coll_util0 = bytes(
            "ansible_collections.{0}.{1}.plugins.module_utils."
            "{2}.util0".format(namespace, collection_name, rolename),
            "utf-8",
        )
        self.assertEqual(
            config["alias_rewrites"],
            [
                (b"ansible.module_utils.util0", coll_util0, b"myutil"),
                (b"ansible.module_utils.util1", coll_util1, b"local1"),
                (b"ansible.module_utils.util1", coll_util1, b"u2"),
                (b"ansible.module_utils.util0", coll_util0, b"tabalias"),
            ],
        )
        shutil.rmtree(src_module_dir_core)
        shutil.rmtree(dest_module_dir_core)

    def test_from_replace(self):
        """Rewrite the `from ansible.module_utils.ROLE... import ...`
        imports to use the collection module_utils, using the production
        FROM_RE matcher - see rewrite_plugin_imports.  A comma-separated
        import list is preserved as is: FROM_RE passes only the first
        name of the list, with its trailing comma, to from_replace, which
        rewrites the module path and keeps the list unchanged."""
        module_name = "util0"
        src_module_dir = Path(src_path) / rolename / "module_utils" / module_name
        src_module_dir.mkdir(parents=True, exist_ok=True)
        dest_base_dir = (
            Path(dest_path) / "ansible_collections" / namespace / collection_name
        )
        dest_module_dir_core = dest_base_dir / "plugins" / "module_utils"
        dest_module_dir = dest_module_dir_core / module_name
        dest_module_dir.mkdir(parents=True, exist_ok=True)

        test_files = ["test0", "test1", "test2", "test3", "__init__"]
        for f in test_files:
            fpath = dest_module_dir / (f + ".py")
            fpath.touch(exist_ok=True)
        gather_module_utils_parts(dest_module_dir_core)

        input = bytes(
            textwrap.dedent("""\
                # pylint: disable=import-error, no-name-in-module
                {0}.basic import AnsibleModule
                {0}.{1} import {2}
                {0}.{1} import {2}, test1
                {0}.{1} import MyError
                {0}.{1}.{3} import (
                    ArgUtil,
                    ArgValidator_ListConnections,
                    ValidationError,
                )  # noqa:E501
                {0}.{1}.{4} import Util
                {0}.{1} import {5}
                """).format(
                "from ansible.module_utils",
                module_name,
                test_files[0],
                test_files[1],
                test_files[2],
                test_files[3],
            ),
            "utf-8",
        )
        expected = bytes(
            textwrap.dedent("""\
                # pylint: disable=import-error, no-name-in-module
                from ansible.module_utils.basic import AnsibleModule
                {0}.{1}.{2}.plugins.module_utils.{3} import {4}
                {0}.{1}.{2}.plugins.module_utils.{3} import {4}, test1
                {0}.{1}.{2}.plugins.module_utils.{3}.__init__ import MyError
                {0}.{1}.{2}.plugins.module_utils.{3}.{5} import (
                    ArgUtil,
                    ArgValidator_ListConnections,
                    ValidationError,
                )  # noqa:E501
                {0}.{1}.{2}.plugins.module_utils.{3}.{6} import Util
                {0}.{1}.{2}.plugins.module_utils.{3} import {7}
                """).format(
                "from ansible_collections",
                namespace,
                collection_name,
                module_name,
                test_files[0],
                test_files[1],
                test_files[2],
                test_files[3],
            ),
            "utf-8",
        )
        config["namespace"] = namespace
        config["collection"] = collection_name
        config["role"] = rolename
        config["src_path"] = Path(src_path) / rolename
        config["dest_path"] = dest_base_dir
        config["module_utils_dir"] = dest_module_dir_core
        config["module_utils"] = [
            [b"util0"],
            [b"util0", b"test3"],
            [b"util0", b"test2"],
            [b"util0", b"test1"],
            [b"util0", b"test0"],
        ]
        config["additional_rewrites"] = []
        output = FROM_RE.sub(from_replace, input)
        self.assertEqual(output, expected)
        shutil.rmtree(src_module_dir)
        shutil.rmtree(dest_module_dir)

    def test_from_replace_role_first(self):
        """A dotted ansible.module_utils import is resolved against the
        module_utils of the role being converted first - see
        gather_module_utils_parts, which retains the ownership of each
        part: a bare name which is a flat utility file of the role is
        qualified with the role, a bare name which is a sub-directory of
        its module_utils keeps its bare name - the sub-directories are
        relocated to the shared collection module_utils - and a bare
        name which the role does not provide is not resolved against
        the utilities of another role at all: an external ansible
        utility - e.g. basic - stays on the original path even when
        another role of the collection provides a module_utils
        sub-directory of the same name.  A dotted path which names
        another role of the collection is an explicit reference to its
        relocated utilities, and is preserved - rewritten to the
        collection path of that role."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / rolename
            src_module_dir = role_path / "module_utils"
            src_module_dir.mkdir(parents=True)
            # a flat utility file of the role - relocated to the
            # role-specific directory of the collection
            (src_module_dir / "util0.py").touch()
            # a module_utils sub-directory of the role - relocated to
            # the shared collection module_utils
            (src_module_dir / "pkg0").mkdir()
            (src_module_dir / "pkg0" / "__init__.py").touch()
            # the role provides neither `basic` nor the utilities of the
            # other role
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_module_dir_core = dest_base_dir / "plugins" / "module_utils"
            # the role-specific directory of the role, holding its flat
            # utility file
            (dest_module_dir_core / rolename / "util0.py").parent.mkdir(parents=True)
            (dest_module_dir_core / rolename / "util0.py").touch()
            # the shared sub-directory of the role
            (dest_module_dir_core / "pkg0" / "__init__.py").parent.mkdir(parents=True)
            (dest_module_dir_core / "pkg0" / "__init__.py").touch()
            (dest_module_dir_core / "pkg0" / "helper.py").touch()
            # a shared sub-directory and a role-specific directory of
            # another role of the collection
            (dest_module_dir_core / "basic" / "__init__.py").parent.mkdir(parents=True)
            (dest_module_dir_core / "basic" / "__init__.py").touch()
            (dest_module_dir_core / "otherrole" / "theirutil.py").parent.mkdir(
                parents=True
            )
            (dest_module_dir_core / "otherrole" / "theirutil.py").touch()
            coll_pkg = "ansible_collections.{0}.{1}.plugins.module_utils".format(
                namespace, collection_name
            )
            input = bytes(
                # the role's own flat utility file - qualified with the
                # role
                "from ansible.module_utils.util0 import run\n"
                "import ansible.module_utils.util0\n"
                # the role's own sub-directory - the shared collection
                # module_utils
                "from ansible.module_utils.pkg0 import helper\n"
                # an external ansible utility - kept on the original
                # path, even though another role provides a shared
                # sub-directory of the same name
                "from ansible.module_utils.basic import AnsibleModule\n"
                "import ansible.module_utils.basic\n"
                # an explicit reference to the utilities of another role
                # - preserved, rewritten to the collection path of that
                # role
                "from ansible.module_utils.otherrole.theirutil import run\n"
                "import ansible.module_utils.otherrole.theirutil\n"
                # a bare name of a utility of another role - not
                # resolved, kept on the original path
                "from ansible.module_utils.theirutil import run\n",
                "utf-8",
            )
            expected = bytes(
                f"from {coll_pkg}.{rolename}.util0 import run\n"
                f"import {coll_pkg}.{rolename}.util0\n"
                f"from {coll_pkg}.pkg0 import helper\n"
                "from ansible.module_utils.basic import AnsibleModule\n"
                "import ansible.module_utils.basic\n"
                f"from {coll_pkg}.otherrole.theirutil import run\n"
                f"import {coll_pkg}.otherrole.theirutil\n"
                "from ansible.module_utils.theirutil import run\n",
                "utf-8",
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["role"] = rolename
            config["src_path"] = role_path
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = dest_module_dir_core
            config["module_utils"] = gather_module_utils_parts(dest_module_dir_core)
            config["additional_rewrites"] = []
            config["alias_rewrites"] = []
            # the imports are rewritten in the same order as in
            # rewrite_plugin_imports: the plain imports first, then the
            # from-imports
            output = IMPORT_RE.sub(import_replace, input)
            output = FROM_RE.sub(from_replace, output)
            self.assertEqual(output, expected)

    def test_from_replace_root_level_import(self):
        """Root-level ansible.module_utils imports: each name of the
        complete import list is resolved independently, and the names are
        grouped in the source order - only the adjacent names which are
        resolved to the same package are grouped in one import, so that
        the imports are emitted in the source order of the names,
        preserving the order in which from ... import binds the names
        (e.g. a repeated alias keeps binding the name of the import which
        bound it in the source): a utility file directly in the
        module_utils dir of the source role is imported from the
        role-specific collection package, a module_utils sub-directory of
        the role from the shared collection module_utils package, while
        the external ansible utilities are kept on the original path.
        The parenthesized form, possibly spanning several lines, and the
        aliases, are supported.  An import whose names are all external
        is left unchanged; an import whose names are all resolved to the
        same collection package is rewritten with the original import
        list preserved verbatim.  The names are separated only on the
        commas of the import list - not on the commas inside a comment,
        whose text is never treated as an imported name - and the
        backslash line continuations of the bare form are parsed as part
        of one complete statement.  The production FROM_RE does not match
        the root-level imports at all - verified at the end of this
        test: they are handled by
        _rewrite_root_from_imports alone, so that a name which resolves to an
        external ansible utility is not redirected to the collection
        module_utils even when the converted tree holds a module_utils
        sub-directory of the same name - see rewrite_plugin_imports."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            role_path = top / "src" / "linux-system-roles" / rolename
            src_module_dir = role_path / "module_utils"
            src_module_dir.mkdir(parents=True)
            for util in ("util0", "util1"):
                (src_module_dir / (util + ".py")).touch()
            # a module_utils sub-directory (package) - not role-specific
            (src_module_dir / "pkg0").mkdir()
            (src_module_dir / "pkg0" / "__init__.py").touch()
            dest_base_dir = (
                top
                / "collections"
                / "ansible_collections"
                / namespace
                / collection_name
            )
            dest_module_dir_core = dest_base_dir / "plugins" / "module_utils"
            # the utility files were copied to plugins/module_utils/ROLE/
            dest_module_dir = dest_module_dir_core / rolename
            dest_module_dir.mkdir(parents=True)
            for util in ("util0", "util1"):
                (dest_module_dir / (util + ".py")).touch()
            # pkg0 was copied to plugins/module_utils/pkg0/
            pkg_dir = dest_module_dir_core / "pkg0"
            pkg_dir.mkdir()
            (pkg_dir / "__init__.py").touch()

            coll_pkg = "from ansible_collections.{0}.{1}.plugins.module_utils.{2}".format(  # noqa: E501
                namespace, collection_name, rolename
            )
            shared_pkg = "from ansible_collections.{0}.{1}.plugins.module_utils".format(  # noqa: E501
                namespace, collection_name
            )
            input = bytes(
                # a single role utility
                "from ansible.module_utils import util0\n"
                "from ansible.module_utils import util0  # noqa:E501\n"
                "from ansible.module_utils import util0 as u\n"
                # external utilities and other names - unchanged
                "from ansible.module_utils import basic\n"
                "from ansible.module_utils import notarole\n"
                # a module_utils sub-directory of the role - imported
                # from the shared collection module_utils package
                "from ansible.module_utils import pkg0\n"
                "from ansible.module_utils import pkg0 as p\n"
                # mixed lists - split in the source order of the names,
                # grouping only the adjacent names of the same package
                "from ansible.module_utils import util0, basic\n"
                "from ansible.module_utils import basic, util0\n"
                "from ansible.module_utils import basic, util1, util0\n"
                "from ansible.module_utils import util0, pkg0\n"
                "from ansible.module_utils import pkg0, basic\n"
                "from ansible.module_utils import basic, pkg0\n"
                "from ansible.module_utils import util0, pkg0, basic\n"
                # aliases in a mixed list
                "from ansible.module_utils import util0 as u, basic as b\n"
                "from ansible.module_utils import pkg0 as p, basic as b\n"
                # repeated aliases - the import which binds the alias in
                # the source keeps binding it after the split
                "from ansible.module_utils import basic as x, util0 as x\n"
                "from ansible.module_utils import pkg0 as x, util0 as x\n"
                # non-adjacent names of the same package - not regrouped
                "from ansible.module_utils import basic, util0, notarole\n"
                # a trailing comment on a mixed list - kept on the last
                # line, with the original separation
                "from ansible.module_utils import util0, basic  # noqa\n"
                "from ansible.module_utils import pkg0, basic  # noqa\n"
                # all the names are role utilities - the original import
                # list is preserved verbatim
                "from ansible.module_utils import util0, util1\n"
                # the parenthesized form, single line
                "from ansible.module_utils import (util0, basic)\n"
                "from ansible.module_utils import (util0, util1)\n"
                "from ansible.module_utils import (pkg0, basic)\n"
                # the parenthesized form, spanning several lines, with
                # aliases and a trailing comment
                "from ansible.module_utils import (\n"
                "    util0 as u,\n"
                "    basic,\n"
                ")  # noqa\n"
                "from ansible.module_utils import (\n"
                "    util0,\n"
                "    util1,\n"
                ")\n"
                # a comment with a comma inside the parenthesized form -
                # the comma does not separate the names, and the text of
                # the comment is not treated as an imported name
                "from ansible.module_utils import (\n"
                "    util0,\n"
                "    # Note, not another import\n"
                ")\n"
                "from ansible.module_utils import (\n"
                "    basic,\n"
                "    util0,\n"
                "    # Note, not another import\n"
                ")\n"
                # a backslash line continuation of the bare form - the
                # whole multiline statement is parsed as one
                "from ansible.module_utils import basic, \\\n"
                "    util0\n"
                "from ansible.module_utils import util0, \\\n"
                "    util1\n"
                # an indented mixed import - the second import line keeps
                # the original indentation
                "def main():\n"
                "    from ansible.module_utils import util0, basic\n"
                "def main():\n"
                "    from ansible.module_utils import pkg0, basic\n"
                # a mixed import in a one-line suite - the split imports
                # are joined into the same statement list, so that the
                # original one-line suite is preserved, instead of
                # emitting the suite prefix once per import
                "def load(): from ansible.module_utils import util0, pkg0\n"
                "if COND: from ansible.module_utils import util0, pkg0  # noqa\n"
                # a path-based import - not handled by _rewrite_root_from_imports
                "from ansible.module_utils.basic import AnsibleModule\n",
                "utf-8",
            )
            expected = bytes(
                f"{coll_pkg} import util0\n"
                f"{coll_pkg} import util0  # noqa:E501\n"
                f"{coll_pkg} import util0 as u\n"
                "from ansible.module_utils import basic\n"
                "from ansible.module_utils import notarole\n"
                f"{shared_pkg} import pkg0\n"
                f"{shared_pkg} import pkg0 as p\n"
                f"{coll_pkg} import util0\n"
                "from ansible.module_utils import basic\n"
                "from ansible.module_utils import basic\n"
                f"{coll_pkg} import util0\n"
                "from ansible.module_utils import basic\n"
                f"{coll_pkg} import util1, util0\n"
                f"{coll_pkg} import util0\n"
                f"{shared_pkg} import pkg0\n"
                f"{shared_pkg} import pkg0\n"
                "from ansible.module_utils import basic\n"
                "from ansible.module_utils import basic\n"
                f"{shared_pkg} import pkg0\n"
                f"{coll_pkg} import util0\n"
                f"{shared_pkg} import pkg0\n"
                "from ansible.module_utils import basic\n"
                f"{coll_pkg} import util0 as u\n"
                "from ansible.module_utils import basic as b\n"
                f"{shared_pkg} import pkg0 as p\n"
                "from ansible.module_utils import basic as b\n"
                "from ansible.module_utils import basic as x\n"
                f"{coll_pkg} import util0 as x\n"
                f"{shared_pkg} import pkg0 as x\n"
                f"{coll_pkg} import util0 as x\n"
                "from ansible.module_utils import basic\n"
                f"{coll_pkg} import util0\n"
                "from ansible.module_utils import notarole\n"
                f"{coll_pkg} import util0\n"
                "from ansible.module_utils import basic  # noqa\n"
                f"{shared_pkg} import pkg0\n"
                "from ansible.module_utils import basic  # noqa\n"
                f"{coll_pkg} import util0, util1\n"
                f"{coll_pkg} import util0\n"
                "from ansible.module_utils import basic\n"
                f"{coll_pkg} import (util0, util1)\n"
                f"{shared_pkg} import pkg0\n"
                "from ansible.module_utils import basic\n"
                f"{coll_pkg} import util0 as u\n"
                "from ansible.module_utils import basic  # noqa\n"
                f"{coll_pkg} import (\n"
                "    util0,\n"
                "    util1,\n"
                ")\n"
                f"{coll_pkg} import (\n"
                "    util0,\n"
                "    # Note, not another import\n"
                ")\n"
                "from ansible.module_utils import basic\n"
                f"{coll_pkg} import util0\n"
                "from ansible.module_utils import basic\n"
                f"{coll_pkg} import util0\n"
                f"{coll_pkg} import util0, \\\n"
                "    util1\n"
                "def main():\n"
                f"    {coll_pkg} import util0\n"
                "    from ansible.module_utils import basic\n"
                "def main():\n"
                f"    {shared_pkg} import pkg0\n"
                "    from ansible.module_utils import basic\n"
                "def load(): "
                f"{coll_pkg} import util0; "
                f"{shared_pkg} import pkg0\n"
                "if COND: "
                f"{coll_pkg} import util0; "
                f"{shared_pkg} import pkg0  # noqa\n"
                "from ansible.module_utils.basic import AnsibleModule\n",
                "utf-8",
            )
            config["namespace"] = namespace
            config["collection"] = collection_name
            config["role"] = rolename
            config["src_path"] = role_path
            config["dest_path"] = dest_base_dir
            config["module_utils_dir"] = dest_module_dir_core
            config["module_utils"] = gather_module_utils_parts(dest_module_dir_core)
            config["additional_rewrites"] = []
            untouched = (
                b"# from ansible.module_utils import util0\n"
                b'DOC = """\nfrom ansible.module_utils import util0\n"""\n'
            )
            input += untouched + (
                b"from ansible.module_utils import  \t(\n    util0, # )\n    basic,\n)\n"
                b"from ansible.module_utils import\tutil0; flag = True\n"
            )
            expected += (
                untouched
                + (
                    f"{coll_pkg} import util0\n"
                    "from ansible.module_utils import basic\n"
                    f"{coll_pkg} import\tutil0; flag = True\n"
                ).encode()
            )
            output = _rewrite_root_from_imports(input)
            self.assertEqual(output, expected)
            # The production FROM_RE does not match the root-level
            # imports at all: it requires a module path after
            # ansible.module_utils, so that the root-level imports are
            # handled by _rewrite_root_from_imports alone, which resolves each
            # name of the complete import list against the module_utils
            # of the role being converted.  Otherwise from_replace,
            # which matches the names against the module_utils of the
            # whole converted tree, could redirect a name of a
            # root-level import list which resolves to an external
            # ansible utility, like basic or pkg0 here, to the
            # collection module_utils
            line = b"from ansible.module_utils import util0, basic"
            self.assertIsNone(FROM_RE.search(line))
            line = b"from ansible.module_utils import basic"
            self.assertIsNone(FROM_RE.search(line))
            line = b"from ansible.module_utils import pkg0"
            self.assertIsNone(FROM_RE.search(line))
            # the dotted imports keep matching
            line = b"from ansible.module_utils.util0 import test0"
            match = FROM_RE.search(line)
            self.assertIsNotNone(match)
            self.assertEqual(match.group(3), b"util0")
            self.assertEqual(match.group(5), b"test0")

    def test_add_rolename(self):
        input = "README.md"
        expected = "README-" + rolename + ".md"
        output = add_rolename(input, rolename)
        self.assertEqual(output, expected)

        input = "README.test.md"
        expected = "README.test-" + rolename + ".md"
        output = add_rolename(input, rolename)
        self.assertEqual(output, expected)

        input = "LICENSE"
        expected = "LICENSE-" + rolename
        output = add_rolename(input, rolename)
        self.assertEqual(output, expected)

    def test_none_dumped_as_null(self):
        """Empty YAML nulls are written as the string null for ansible-lint."""
        # fmt: off
        src = textwrap.dedent(
            """\
            ---
            argument_specs:
              main:
                options:
                  some_option:
                    type: str
                    default:
                    choices:
                      - ""
                      -
                      - none
            """
        )
        expected = textwrap.dedent(
            """\
            ---
            argument_specs:
              main:
                options:
                  some_option:
                    type: str
                    default: null
                    choices:
                      - ""
                      - null
                      - none
            """
        )
        # fmt: on
        tmpdir = tempfile.TemporaryDirectory()
        filepath = Path(tmpdir.name) / "argument_specs.yml"
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(src)
        transformer_args = {
            "namespace": namespace,
            "collection": collection_name,
            "prefix": prefixdot,
            "subrole_prefix": "",
            "replace_dot": "_",
            "role_modules": set(),
            "src_owner": "linux-system-roles",
            "top_dir": dest_path,
            "extra_mapping_src_owner": [],
            "extra_mapping_src_role": [],
            "extra_mapping_dest_prefix": [],
            "extra_mapping_dest_role": [],
        }
        lsrft = LSRFileTransformerBase(
            str(filepath), rolename, newrolename, transformer_args
        )
        lsrft.run()
        out = StringIO()
        lsrft.outputstream = out
        lsrft.write()
        self.assertEqual(expected, out.getvalue())
