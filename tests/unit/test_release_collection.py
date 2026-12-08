# SPDX-License-Identifier: MIT
"""Test the plugin ownership state handling of release_collection.py.

--force removes the collection destination directory and rebuilds the
collection from scratch: the plugin ownership records of the removed
collection must be cleared from the state file of the destination tree
- they describe the plugin files which were removed with the directory,
and they are retained until their files are reconciled, see
lsr_role2collection.py _load_plugin_ownership, so they would keep
rejecting the plugins which the new build of the collection ships with
the same names.  --keep preserves the records, like the directory
itself.  The entries of the other collections of the state file are
left unchanged in both cases."""

import hashlib
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "release_collection_under_test", REPO / "release_collection.py"
)
release_collection = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_collection)

STATE_FILENAME = ".lsr_role2collection_state.json"
NAMESPACE = "fedora"
COLLECTION = "system_roles"
FQCN = f"{NAMESPACE}.{COLLECTION}"
OTHER_FQCN = "other.vendor"
# the source of the plugin which the removed collection shipped - the
# role of the new build ships a plugin with the same name and a
# different content
OLD_CONTENT = b"# the plugin of the role which is gone\n"
NEW_CONTENT = b"VALUE = 'metrics'\n"
OLD_SOURCE = hashlib.sha256(OLD_CONTENT).hexdigest()
# the entry of another collection of the state file - it must be left
# unchanged
OTHER_ENTRY = {
    "plugins": {
        "plugins/modules/bar.py": {
            "owner": "somebody",
            "source": hashlib.sha256(b"# other collection\n").hexdigest(),
        }
    },
    "builtin_usage": {"ping": ["arole"]},
}


class UpdateCollectionPluginOwnershipState(unittest.TestCase):
    """update_collection clears the plugin ownership state of the
    collection which --force removes, and preserves it under --keep."""

    def setup_tree(self, top, role_plugin):
        """Create in top the source role, the collection directory of a
        previous build, and the plugin ownership state which holds a
        record of the previous build of the collection - a plugin owned
        by a role which the new build does not convert - and a record
        of another collection.  Returns (args, galaxy, coll_rel,
        coll_dir, state_path).  The role ships the plugin with the
        given content, or no plugin at all when it is None."""
        main_role = top / "src" / "metrics"
        (main_role / "tasks").mkdir(parents=True)
        (main_role / "tasks" / "main.yml").write_text("[]\n")
        if role_plugin is not None:
            (main_role / "library").mkdir()
            (main_role / "library" / "foo.py").write_bytes(role_plugin)
        coll_dir = top / "dest" / "ansible_collections" / NAMESPACE / COLLECTION
        coll_dir.mkdir(parents=True)
        # a file of the collection which is there before the run - it
        # must be gone after a --force run, and still there after a
        # --keep run
        (coll_dir / "stale.txt").write_text("left over from the previous build\n")
        state = {
            FQCN: {
                "plugins": {
                    "plugins/modules/foo.py": {"owner": "oldrole", "source": OLD_SOURCE}
                },
                "builtin_usage": {"debug": ["oldrole"]},
            },
            OTHER_FQCN: OTHER_ENTRY,
        }
        state_path = top / "dest" / STATE_FILENAME
        state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        coll_rel_yml = top / "collection_release.yml"
        coll_rel_yml.write_text("metrics:\n  ref: main\n")
        args = SimpleNamespace(
            src_path=str(top / "src"),
            dest_path=str(top / "dest"),
            src_owner="linux-system-roles",
            include=["metrics"],
            exclude=[],
            extra_mapping=None,
            skip_git=True,
            skip_changelog=True,
            no_update=False,
            no_auto_version=True,
            use_commit_hash=False,
            use_commit_hash_role=[],
            force=False,
            keep=False,
            rpm=None,
            changelog_rst=False,
            save_current_changelog=False,
            ee_base_image="quay.io/ansible/creator-ee:latest",
            galaxy_yml=SimpleNamespace(name=str(top / "galaxy.yml")),
            collection_release_yml=SimpleNamespace(name=str(coll_rel_yml)),
        )
        galaxy = {
            "namespace": NAMESPACE,
            "name": COLLECTION,
            "version": "1.0.0",
            "dependencies": {},
        }
        coll_rel = {"metrics": {"ref": "main"}}
        return args, galaxy, coll_rel, coll_dir, state_path

    def update_collection(self, args, galaxy, coll_rel):
        """Run update_collection from the repository directory, like
        release_collection.py is run: role_to_collection invokes
        lsr_role2collection.py, and create_collection_extra_files reads
        the files of the lsr_role2collection directory, with relative
        paths."""
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(REPO)
        release_collection.update_collection(args, galaxy, coll_rel)

    @staticmethod
    def read_state(state_path):
        return json.loads(state_path.read_text())

    def test_force_clears_the_entry_of_the_removed_collection(self):
        """The records of the collection which --force removes are
        cleared from the plugin ownership state, so that they do not
        keep rejecting the plugins of the new build with the same
        names: the role ships a plugin with the name of a plugin of the
        removed collection, with a different content."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            args, galaxy, coll_rel, coll_dir, state_path = self.setup_tree(
                top, NEW_CONTENT
            )
            args.force = True
            # the rebuild must not fail with the plugin collision of
            # the stale record - 'one of the plugins must be renamed'
            self.update_collection(args, galaxy, coll_rel)
            # the collection directory was removed and rebuilt
            self.assertFalse((coll_dir / "stale.txt").exists())
            foo = coll_dir / "plugins" / "modules" / "foo.py"
            self.assertEqual(foo.read_bytes(), NEW_CONTENT)
            state = self.read_state(state_path)
            entry = state[FQCN]
            # the entry of the collection holds the records of the new
            # build alone - the stale record of the removed collection,
            # and its builtin usage, are gone
            self.assertEqual(
                entry["plugins"]["plugins/modules/foo.py"]["owner"], "metrics"
            )
            self.assertNotIn("oldrole", json.dumps(entry))
            self.assertNotIn("debug", entry.get("builtin_usage", {}))
            # the entry of the other collection is unchanged
            self.assertEqual(state[OTHER_FQCN], OTHER_ENTRY)

    def test_keep_preserves_the_entry_of_the_collection(self):
        """The plugin ownership state is preserved under --keep, like
        the collection directory: the records of the collection still
        hold the entry of the role which owns the plugin."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            # the role ships no plugin - the retained record of the
            # absent owner is not reconciled by the conversion
            args, galaxy, coll_rel, coll_dir, state_path = self.setup_tree(top, None)
            args.keep = True
            self.update_collection(args, galaxy, coll_rel)
            # the collection directory was kept
            self.assertTrue((coll_dir / "stale.txt").exists())
            state = self.read_state(state_path)
            entry = state[FQCN]
            self.assertEqual(
                entry["plugins"]["plugins/modules/foo.py"],
                {"owner": "oldrole", "source": OLD_SOURCE},
            )
            self.assertEqual(state[OTHER_FQCN], OTHER_ENTRY)

    def test_force_without_a_state_file(self):
        """--force of a collection without a plugin ownership state
        file does not fail: there is nothing to clear, and the
        conversions of the run record their own plugins."""
        with tempfile.TemporaryDirectory() as tmpdir:
            top = Path(tmpdir)
            args, galaxy, coll_rel, coll_dir, state_path = self.setup_tree(top, None)
            state_path.unlink()
            args.force = True
            self.update_collection(args, galaxy, coll_rel)
            # the conversion of the role saved its own records
            state = self.read_state(state_path)
            self.assertNotIn("oldrole", json.dumps(state))
            self.assertNotIn(OTHER_FQCN, state)

    def test_force_without_the_collection_directory(self):
        """The plugin ownership records are cleared whenever the
        collection is rebuilt with --force, also when its directory is
        already absent: a build which failed after the records were
        saved, or a tree which was removed by hand, leaves them behind,
        and they would keep rejecting the plugins of the new build
        with the same names.  --keep keeps them, whatever --force
        says - it keeps whatever is there."""
        with self.subTest(case="--force clears the records of the absent collection"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                args, galaxy, coll_rel, coll_dir, state_path = self.setup_tree(
                    top, NEW_CONTENT
                )
                # the collection directory of the previous build is
                # gone - only its records are left behind
                shutil.rmtree(coll_dir)
                args.force = True
                # the rebuild must not fail with the plugin collision
                # of the stale record - 'one of the plugins must be
                # renamed'
                self.update_collection(args, galaxy, coll_rel)
                # the collection was rebuilt from scratch
                foo = coll_dir / "plugins" / "modules" / "foo.py"
                self.assertEqual(foo.read_bytes(), NEW_CONTENT)
                state = self.read_state(state_path)
                entry = state[FQCN]
                # the entry of the collection holds the records of the
                # new build alone
                self.assertEqual(
                    entry["plugins"]["plugins/modules/foo.py"]["owner"], "metrics"
                )
                self.assertNotIn("oldrole", json.dumps(entry))
                # the entry of the other collection is unchanged
                self.assertEqual(state[OTHER_FQCN], OTHER_ENTRY)

        with self.subTest(case="--keep wins over --force"):
            with tempfile.TemporaryDirectory() as tmpdir:
                top = Path(tmpdir)
                # the role ships no plugin - the retained record of the
                # absent owner is not reconciled by the conversion
                args, galaxy, coll_rel, coll_dir, state_path = self.setup_tree(
                    top, None
                )
                shutil.rmtree(coll_dir)
                args.force = True
                args.keep = True
                self.update_collection(args, galaxy, coll_rel)
                # the records are kept - --keep keeps whatever is
                # there, whatever --force says
                state = self.read_state(state_path)
                entry = state[FQCN]
                self.assertEqual(
                    entry["plugins"]["plugins/modules/foo.py"],
                    {"owner": "oldrole", "source": OLD_SOURCE},
                )
                self.assertEqual(state[OTHER_FQCN], OTHER_ENTRY)


if __name__ == "__main__":
    unittest.main()
