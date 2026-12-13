"""Tests for static schema-drift detection (orm_lens/drift.py).

The replay has to be right in both directions, and the *blocking* decision has
to stay narrow: only "code expects a column that will not exist" fails a
build. Extra columns are noise far more often than bugs, and a static analyzer
cannot see mixin-injected fields — blocking on those would train people to
pass --exit-zero permanently, which costs more than the check is worth.

Run: python -m unittest discover cli/tests -v
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orm_lens.drift import (
    ADVISORY_MARK,
    BLOCKING_MARK,
    LEGEND_LINES,
    DriftReport,
    ModelDrift,
    detect_drift,
    format_drift,
    replay_app,
)
from orm_lens.migrations_parser import (
    _read_migration_tree,
    analyze_migration_risks,
    describe_migration_dependency,
)
from orm_lens.parser import scan_workspace
from tests.test_nested_abstract_bases import write_project

HEADER = "from django.db import migrations, models\n\n\n"


def _symlinks_supported() -> bool:
    """Whether this process can create a directory symlink."""
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target"
            target.mkdir()
            (root / "link").symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    return True


def _migration(body: str, deps: str = "[]") -> str:
    return (
        f"{HEADER}class Migration(migrations.Migration):\n"
        f"    dependencies = {deps}\n"
        f"    operations = [\n{body}    ]\n"
    )


class ReplayTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.migrations = self.root / "blog" / "migrations"
        self.migrations.mkdir(parents=True)

    def _write(self, name: str, body: str, deps: str = "[]") -> None:
        (self.migrations / name).write_text(_migration(body, deps), encoding="utf-8")

    def test_drift_replays_annotated_operations(self) -> None:
        for annotation in ("list", "ClassVar[list]"):
            with self.subTest(annotation=annotation):
                migration = self.migrations / "0001_initial.py"
                source = _migration(
                    '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
                ).replace("operations = [", f"operations: {annotation} = [")
                migration.write_text("from typing import ClassVar\n" + source, encoding="utf-8")
                report = detect_drift(self.root, declared={"blog": {"post": {"title"}}})
                self.assertEqual(report.drifted, [])

    def test_drift_ignores_an_annotation_without_operations_value(self) -> None:
        migration = self.migrations / "0001_initial.py"
        source = _migration(
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        migration.write_text(source + "    operations: list\n", encoding="utf-8")
        report = detect_drift(self.root, declared={"blog": {"post": {"title"}}})
        self.assertEqual(report.drifted, [])

    def test_drift_only_replays_operations_bound_by_migration_class(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        migration = self.migrations / "0002_note.py"
        for body, expected in [
            ("    operations = []\n", {"title"}),
            ("    pass\n", {"title"}),
            ("    operations = operations\n", {"title", "note"}),
            ("    operations = operations\n    operations = []\n", {"title"}),
        ]:
            with self.subTest(body=body):
                migration.write_text(
                    HEADER
                    + 'operations = [migrations.AddField("post", "note", None)]\n'
                    + "class Migration(migrations.Migration):\n"
                    + '    dependencies = [("blog", "0001_initial")]\n'
                    + body,
                    encoding="utf-8",
                )
                state, _ = replay_app(self.migrations)
                self.assertEqual(state["post"], expected)

    def test_drift_keeps_operations_lists_it_cannot_fully_evaluate(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        add = 'migrations.AddField("post", "note", None)'
        more = 'migrations.AddField("post", "extra", None)'
        drop = 'migrations.RemoveField("post", "title")'
        back = 'migrations.AddField("post", "title", None)'
        migration = self.migrations / "0002_note.py"
        for module, body, expected in [
            # label-studio and wagtail pick the list by database vendor.
            ("", f"    if VENDOR:\n        operations = [{add}]\n    else:\n        operations = []\n",
             {"title", "note"}),
            ("", f"    operations = []\n    if VENDOR:\n        operations = [{add}]\n",
             {"title", "note"}),
            ("", f"    operations = [{add}]\n    operations = list(operations)\n", {"title", "note"}),
            ("", f"    operations = [{add}]\n    operations += [{more}]\n",
             {"title", "note", "extra"}),
            (f"operations = [{add}]\n", "    operations = operations + []\n", {"title", "note"}),
            (f"OPS = [{add}]\n", "    operations = OPS\n", {"title", "note"}),
            # The name no longer holds the list when the class reads it.
            (f"OPS = [{add}]\nOPS, = ([],)\n", "    operations = OPS\n", {"title"}),
            (f"OPS = [{add}]\ndef OPS(): pass\n", "    operations = OPS\n", {"title"}),
            # Concatenation is read in operand order.
            (f"FIRST = [{add}]\n", f"    operations = FIRST + [{more}]\n",
             {"title", "note", "extra"}),
            (f"OPS = [{drop}]\nOPS += [{back}]\n", "    operations = OPS\n", {"title"}),
            (f"OPS = [{back}]\n", f"    operations = OPS + [{drop}]\n", set()),
            # ``+=`` extends a list picked in a branch, and the module's list.
            (f"OPS = [{drop}]\n",
             f"    if VENDOR:\n        operations = OPS\n    operations += [{add}]\n", {"note"}),
            (f"operations = [{add}]\n", f"    operations += [{more}]\n",
             {"title", "note", "extra"}),
            ("", f"    operations = [{add}]\n    if VENDOR:\n        operations = [{more}]\n"
             "    operations = operations + []\n", {"title", "note", "extra"}),
            # Anything else that rebinds the name ends the list.
            (f"OPS = [{add}]\nfrom .constants import OPS\n", "    operations = OPS\n", {"title"}),
            (f"OPS = [{add}]\nOPS *= 0\n", "    operations = OPS\n", {"title"}),
            # A branch sees what is bound above it, not below.
            ("", f"    OPS = [{add}]\n    if VENDOR:\n        operations = OPS\n    OPS = []\n",
             {"title", "note"}),
            ("", f"    if VENDOR:\n        OPS = [{add}]\n        operations = OPS\n",
             {"title", "note"}),
            # A class Migration inherits from counts, an unrelated one does not.
            (f"class Holder:\n    operations = [{add}]\n", "    operations = Holder.operations\n",
             {"title", "note"}),
            (f"class Holder:\n    operations = [{add}]\n", "    operations = []\n", {"title"}),
            (f"def build():\n    operations = [{add}]\n    return operations\n",
             "    operations = build()\n", {"title", "note"}),
        ]:
            with self.subTest(module=module, body=body):
                migration.write_text(
                    HEADER + module + "class Migration(migrations.Migration):\n" + body,
                    encoding="utf-8",
                )
                state, _ = replay_app(self.migrations)
                self.assertEqual(state["post"], expected)

    def _write_migrations_with_unparenthesized_except(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        migration = _migration(
            '        migrations.AddField("post", "slug", models.CharField(max_length=20)),\n',
            '[("blog", "0001_initial")]',
        )
        helper = (
            "def backfill():\n"
            "    try:\n"
            "        pass\n"
            "    except ValueError, TypeError:\n"
            "        pass\n\n\n"
        )
        (self.migrations / "0002_slug.py").write_text(
            migration.replace(HEADER, HEADER + helper, 1), encoding="utf-8"
        )

    def test_drift_replays_migration_with_unparenthesized_except(self) -> None:
        self._write_migrations_with_unparenthesized_except()
        report = detect_drift(self.root, declared={"blog": {"post": {"title", "slug"}}})
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual(report.drifted, [])

    def test_risk_analyzes_migration_with_unparenthesized_except(self) -> None:
        self._write_migrations_with_unparenthesized_except()
        findings = analyze_migration_risks(str(self.root), current_schema={})
        self.assertIn(
            ("add_field_not_null_no_default", "0002_slug", "slug"),
            [(finding.rule, finding.migration, finding.field) for finding in findings],
        )

    def test_dependency_graph_includes_migration_with_unparenthesized_except(self) -> None:
        self._write_migrations_with_unparenthesized_except()
        result = describe_migration_dependency("blog", str(self.root))
        self.assertEqual(result["leaves"], ["0002_slug"])
        self.assertEqual(result["migrations"][1]["operations"], ["AddField"])

    def test_create_model_seeds_the_field_set(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[\n'
            '            ("id", models.AutoField(primary_key=True)),\n'
            '            ("title", models.CharField(max_length=10)),\n'
            "        ]),\n",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 1)
        # `id` is implicit and must not count as drift either way.
        self.assertEqual(state, {"post": {"title"}})

    def test_add_and_remove_field(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        self._write(
            "0002_x.py",
            '        migrations.AddField(model_name="post", name="slug",'
            " field=models.CharField(max_length=1)),\n"
            '        migrations.RemoveField(model_name="post", name="title"),\n',
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"post": {"slug"}})

    def test_rename_field_moves_the_name(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        self._write(
            "0002_x.py",
            '        migrations.RenameField(model_name="post",'
            ' old_name="title", new_name="headline"),\n',
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"post": {"headline"}})

    def test_drift_replays_local_structural_operation_subclasses(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        (self.migrations / "0002_custom.py").write_text(
            HEADER
            + "class AddFieldWithDefault(migrations.AddField):\n"
            + "    def database_forwards(self, *args):\n"
            + "        pass\n\n"
            + "class RemoveFieldOrSkip(migrations.RemoveField):\n"
            + "    pass\n\n"
            + "class RemoveTitle(RemoveFieldOrSkip):\n"
            + "    pass\n\n"
            + "class Unrelated:\n"
            + "    pass\n\n"
            + "class CustomState(migrations.AddField):\n"
            + "    def state_forwards(self, app_label, state):\n"
            + "        pass\n\n"
            + "class AssignedState(migrations.AddField):\n"
            + "    state_forwards = lambda self, app_label, state: None\n\n"
            + "class InheritedAssignedState(AssignedState):\n"
            + "    pass\n\n"
            + "class AnnotatedState(migrations.AddField):\n"
            + "    state_forwards: object = lambda self, app_label, state: None\n\n"
            + "class Migration(migrations.Migration):\n"
            + '    dependencies = [("blog", "0001_initial")]\n'
            + "    operations = [\n"
            + '        AddFieldWithDefault(model_name="post", name="slug", field=None),\n'
            + '        RemoveTitle(model_name="post", name="title"),\n'
            + '        Unrelated(model_name="post", name="ignored"),\n'
            + '        CustomState(model_name="post", name="ignored", field=None),\n'
            + '        InheritedAssignedState(model_name="post", name="assigned", field=None),\n'
            + '        AnnotatedState(model_name="post", name="annotated", field=None),\n'
            + "    ]\n",
            encoding="utf-8",
        )

        report = detect_drift(self.root, declared={"blog": {"post": {"slug"}}})
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual(report.drifted, [])

    # --- operation subclasses imported from a helper module (#463) --------

    ADD_FIELD_IF_MISSING = (
        "class AddFieldIfMissing(migrations.AddField):\n"
        "    def database_forwards(self, app_label, schema_editor, from_state, to_state):\n"
        "        pass\n"
    )

    def _drift_with_helper(
        self, helper: str | None, imports: str, call: str, module: str = "helpers/ops.py"
    ) -> DriftReport:
        """``post.note`` is added only by ``call``, a class from ``module``.

        The shape of PostHog's ``AddFieldIfMissing``: the model declares
        ``note``, and the one migration that adds it imports the operation.
        With ``helper=None`` the test has already put the module in place.
        """
        if helper is not None:
            path = self.root / module
            path.parent.mkdir(parents=True, exist_ok=True)
            (path.parent / "__init__.py").touch()
            path.write_text(HEADER + helper, encoding="utf-8")
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        migration = _migration(
            f'        {call}(model_name="post", name="note", field=models.TextField(null=True)),\n',
            '[("blog", "0001_initial")]',
        )
        (self.migrations / "0002_note.py").write_text(
            migration.replace(HEADER, HEADER + imports + "\n\n\n", 1), encoding="utf-8"
        )
        return detect_drift(self.root, declared={"blog": {"post": {"title", "note"}}})

    def test_drift_replays_an_operation_subclass_imported_from_a_helper(self) -> None:
        forms = [
            ("from helpers.ops import AddFieldIfMissing", "AddFieldIfMissing", "helpers/ops.py"),
            ("from helpers.ops import AddFieldIfMissing as AddNote", "AddNote", "helpers/ops.py"),
            ("import helpers.ops", "helpers.ops.AddFieldIfMissing", "helpers/ops.py"),
            ("import helpers.ops as ops", "ops.AddFieldIfMissing", "helpers/ops.py"),
            ("from helpers import ops", "ops.AddFieldIfMissing", "helpers/ops.py"),
            # A relative import of a module in the app's own package.
            ("from ..ops import AddFieldIfMissing", "AddFieldIfMissing", "blog/ops.py"),
        ]
        for imports, call, module in forms:
            with self.subTest(imports=imports):
                report = self._drift_with_helper(self.ADD_FIELD_IF_MISSING, imports, call, module)
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual(report.drifted, [])

    def test_imported_subclass_that_changes_the_state_is_still_ignored(self) -> None:
        for method in ("state_forwards(self, app_label, state)", "__init__(self, *args, **kwargs)"):
            helper = (
                "class AddFieldIfMissing(migrations.AddField):\n"
                f"    def {method}:\n"
                "        pass\n"
            )
            for imports, call in (
                ("from helpers.ops import AddFieldIfMissing", "AddFieldIfMissing"),
                ("import helpers.ops", "helpers.ops.AddFieldIfMissing"),
            ):
                with self.subTest(method=method, imports=imports):
                    report = self._drift_with_helper(helper, imports, call)
                    self.assertEqual(
                        [d.missing_in_migrations for d in report.drifted], [["note"]]
                    )

    def test_helper_override_in_a_class_body_branch_follows_the_executed_branch(self) -> None:
        # The module block runs, so the import sees ``Op``. ``state_forwards``
        # inside ``if True`` is the method the class has; replaying AddField
        # would hide the missing field. The same method inside ``if False``
        # is not on the class, so the operation is still replayed.
        executed = (
            "if True:\n"
            "    class Op(migrations.AddField):\n"
            "        if True:\n"
            "            def state_forwards(self, app_label, state):\n"
            "                pass\n"
        )
        unexecuted = (
            "if True:\n"
            "    class Op(migrations.AddField):\n"
            "        if False:\n"
            "            def state_forwards(self, app_label, state):\n"
            "                pass\n"
        )
        cases = (("executed", executed, [["note"]]), ("unexecuted", unexecuted, []))
        for label, helper, missing in cases:
            with self.subTest(label=label):
                report = self._drift_with_helper(helper, "from helpers.ops import Op", "Op")
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_imported_class_that_does_not_extend_add_field_is_ignored(self) -> None:
        for helper in (
            "class AddFieldIfMissing:\n    pass\n",
            "class AddFieldIfMissing(migrations.RunPython):\n    pass\n",
        ):
            with self.subTest(helper=helper):
                report = self._drift_with_helper(
                    helper, "from helpers.ops import AddFieldIfMissing", "AddFieldIfMissing"
                )
                self.assertEqual([d.missing_in_migrations for d in report.drifted], [["note"]])

    def test_imported_operation_that_cannot_be_found_or_read_is_ignored(self) -> None:
        add = self.ADD_FIELD_IF_MISSING
        broken = add + "def broken(:\n"
        cases = [
            # helpers/ops.py defines a matching class, but it is not the
            # module imported: nothing is guessed from the class name.
            (add, "from vendor.ops import AddFieldIfMissing", "AddFieldIfMissing"),
            (add, "import vendor.ops", "vendor.ops.AddFieldIfMissing"),
            # The module is there, but defines no such class.
            (add, "from helpers.ops import AddNote", "AddNote"),
            # The module is there, but does not parse.
            (broken, "from helpers.ops import AddFieldIfMissing", "AddFieldIfMissing"),
        ]
        for helper, imports, call in cases:
            with self.subTest(imports=imports, call=call):
                report = self._drift_with_helper(helper, imports, call)
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], [["note"]])

    def test_imported_name_replaced_later_in_the_migration_is_ignored(self) -> None:
        # Python calls whatever the name is bound to last, so once the
        # imported class is replaced the call no longer adds the field.
        imported = "from helpers.ops import AddFieldIfMissing as AddIf\n"
        cases = [
            (imported + "def AddIf(**kwargs):\n    return migrations.RunPython(print)", "AddIf"),
            (imported + "AddIf = migrations.RunPython", "AddIf"),
            (imported + "AddIf: type = migrations.RunPython", "AddIf"),
            (imported + "AddIf += ()", "AddIf"),
            (imported + "Other, AddIf = None, migrations.RunPython", "AddIf"),
            (imported + "class AddIf(migrations.RunPython):\n    pass", "AddIf"),
            (imported + "from vendor.ops import AddIf", "AddIf"),
            ("import helpers.ops as ops\nops = None", "ops.AddFieldIfMissing"),
        ]
        for imports, call in cases:
            with self.subTest(imports=imports):
                report = self._drift_with_helper(self.ADD_FIELD_IF_MISSING, imports, call)
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], [["note"]])

    def test_latest_binding_of_an_imported_name_wins(self) -> None:
        cases = [
            # Imported again after being replaced: the import is in effect.
            (
                "AddIf = migrations.RunPython\n"
                "from helpers.ops import AddFieldIfMissing as AddIf",
                "AddIf",
            ),
            # An annotation without a value does not rebind the name.
            (
                "from helpers.ops import AddFieldIfMissing as AddIf\nAddIf: type",
                "AddIf",
            ),
            # Setting an attribute does not rebind the name.
            ("import helpers.ops\nhelpers.ops.flag = True", "helpers.ops.AddFieldIfMissing"),
        ]
        for imports, call in cases:
            with self.subTest(imports=imports):
                report = self._drift_with_helper(self.ADD_FIELD_IF_MISSING, imports, call)
                self.assertEqual(report.drifted, [])

    def _link(self, link: Path, target: Path) -> None:
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks are not supported here: {exc}")

    def test_helper_symlinked_from_outside_the_root_is_not_read(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        outside = Path(td.name) / "helpers"
        outside.mkdir()
        (outside / "__init__.py").touch()
        (outside / "ops.py").write_text(HEADER + self.ADD_FIELD_IF_MISSING, encoding="utf-8")
        (outside / "more.py").write_text(HEADER + self.ADD_FIELD_IF_MISSING, encoding="utf-8")
        # A linked file inside a real package, and a linked package.
        (self.root / "helpers").mkdir()
        (self.root / "helpers" / "__init__.py").touch()
        self._link(self.root / "helpers" / "ops.py", outside / "ops.py")
        self._link(self.root / "vendor", outside)
        for imports, call in (
            ("from helpers.ops import AddFieldIfMissing", "AddFieldIfMissing"),
            ("from vendor.more import AddFieldIfMissing", "AddFieldIfMissing"),
        ):
            with self.subTest(imports=imports):
                report = self._drift_with_helper(None, imports, call)
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], [["note"]])

    def test_helper_symlinked_inside_the_root_is_read_once(self) -> None:
        shared = self.root / "shared" / "ops.py"
        shared.parent.mkdir()
        shared.write_text(HEADER + self.ADD_FIELD_IF_MISSING, encoding="utf-8")
        (self.root / "helpers").mkdir()
        (self.root / "helpers" / "__init__.py").touch()
        self._link(self.root / "helpers" / "ops.py", shared)
        self._link(self.root / "helpers" / "more.py", shared)
        report = self._drift_with_helper(
            None, "from helpers.ops import AddFieldIfMissing", "AddFieldIfMissing"
        )
        self.assertEqual(report.drifted, [])
        # A second link to the same file is not parsed again.
        note = (self.migrations / "0002_note.py").read_text(encoding="utf-8")
        (self.migrations / "0003_more.py").write_text(
            note.replace("helpers.ops", "helpers.more").replace(
                '("blog", "0001_initial")', '("blog", "0002_note")'
            ),
            encoding="utf-8",
        )
        with patch("orm_lens.drift._read_migration_tree", wraps=_read_migration_tree) as read:
            report = detect_drift(self.root, declared={"blog": {"post": {"title", "note"}}})
        self.assertEqual(report.drifted, [])
        self.assertEqual([c.args[0] for c in read.call_args_list].count(shared.resolve()), 1)

    def test_each_helper_module_is_parsed_once_per_run(self) -> None:
        self._drift_with_helper(
            self.ADD_FIELD_IF_MISSING, "import helpers.ops", "helpers.ops.AddFieldIfMissing"
        )
        note = (self.migrations / "0002_note.py").read_text(encoding="utf-8")
        (self.migrations / "0003_note_again.py").write_text(
            note.replace('("blog", "0001_initial")', '("blog", "0002_note")'), encoding="utf-8"
        )
        shop = self.root / "shop" / "migrations"
        shop.mkdir(parents=True)
        (shop / "0001_note.py").write_text(note, encoding="utf-8")

        with patch("orm_lens.drift._read_migration_tree", wraps=_read_migration_tree) as read:
            report = detect_drift(self.root, declared={"blog": {"post": {"title", "note"}}})

        self.assertEqual(report.migrations_replayed, 4)
        helper = (self.root / "helpers" / "ops.py").resolve()
        self.assertEqual([c.args[0] for c in read.call_args_list].count(helper), 1)

    def test_helper_class_replaced_later_in_its_module_is_not_structural(self) -> None:
        # Python calls the function: the class was rebound. Replaying the
        # class adds ``note`` and hides the missing migration.
        helper = (
            "class Op(migrations.AddField):\n"
            "    pass\n"
            "\n"
            "def Op(**kwargs):\n"
            "    return migrations.RunPython(lambda *args, **kwargs: None)\n"
        )
        report = self._drift_with_helper(helper, "from helpers.ops import Op", "Op")
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual([d.missing_in_migrations for d in report.drifted], [["note"]])

    def test_symlinked_migration_does_not_share_a_helper_lookup_with_a_sibling(self) -> None:
        # ``..ops`` is resolved from the file's real directory. The symlink
        # is replayed first and misses; a cache keyed by the lexical folder
        # then makes the sibling miss ``blog/ops.py`` too.
        (self.root / "blog" / "__init__.py").touch()
        (self.root / "blog" / "ops.py").write_text(
            HEADER + self.ADD_FIELD_IF_MISSING, encoding="utf-8"
        )
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        link_body = _migration(
            '        AddFieldIfMissing(model_name="post", name="ignored", field=None),\n',
            '[("blog", "0001_initial")]',
        ).replace(HEADER, HEADER + "from ..ops import AddFieldIfMissing\n\n\n", 1)
        target = self.root / "other" / "pkg" / "0002_link.py"
        target.parent.mkdir(parents=True)
        target.write_text(link_body, encoding="utf-8")
        self._link(self.migrations / "0002_link.py", target)
        note = _migration(
            '        AddFieldIfMissing(model_name="post", name="note", field=None),\n',
            '[("blog", "0002_link")]',
        ).replace(HEADER, HEADER + "from ..ops import AddFieldIfMissing\n\n\n", 1)
        (self.migrations / "0003_note.py").write_text(note, encoding="utf-8")
        report = detect_drift(self.root, declared={"blog": {"post": {"title", "note"}}})
        self.assertEqual(report.drifted, [])

    def test_import_inside_an_executed_module_block_is_collected(self) -> None:
        report = self._drift_with_helper(
            self.ADD_FIELD_IF_MISSING,
            "if True:\n    from helpers.ops import AddFieldIfMissing",
            "AddFieldIfMissing",
        )
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual(report.drifted, [])

    def test_helper_named_addfield_that_overrides_state_is_not_matched_by_name(self) -> None:
        # The call is spelled ``AddField(...)``. The imported class overrides
        # state_forwards and does not add the field; Django's own AddField,
        # and a helper subclass that does not override state, still do.
        overridden = (
            "class AddField(migrations.AddField):\n"
            "    def state_forwards(self, app_label, state):\n"
            "        pass\n"
        )
        plain = "class AddField(migrations.AddField):\n    pass\n"
        cases = (
            (overridden, "from helpers.ops import AddField", [["note"]]),
            (plain, "from helpers.ops import AddField", []),
            (plain, "from django.db.migrations import AddField", []),
        )
        for helper, imports, missing in cases:
            with self.subTest(imports=imports, helper=helper):
                report = self._drift_with_helper(helper, imports, "AddField")
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_import_after_a_local_class_replaces_that_class(self) -> None:
        # ``class Op`` runs first, then the import rebinds the name. The
        # call reaches the helper, which does add ``note``.
        report = self._drift_with_helper(
            self.ADD_FIELD_IF_MISSING.replace("AddFieldIfMissing", "Op"),
            "class Op:\n    pass\nfrom helpers.ops import Op",
            "Op",
        )
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual(report.drifted, [])

    def test_ambiguous_absolute_helper_import_stays_unresolved(self) -> None:
        # ``blog/helpers/ops.py`` is nearer than the project-root module.
        # Both define the name, so neither one is safe to replay.
        nearer = self.root / "blog" / "helpers" / "ops.py"
        nearer.parent.mkdir(parents=True)
        (nearer.parent / "__init__.py").touch()
        nearer.write_text(
            HEADER + "class AddFieldIfMissing(migrations.AddField):\n    pass\n",
            encoding="utf-8",
        )
        root_helper = (
            "class AddFieldIfMissing(migrations.AddField):\n"
            "    def state_forwards(self, app_label, state):\n"
            "        pass\n"
        )
        report = self._drift_with_helper(
            root_helper,
            "from helpers.ops import AddFieldIfMissing",
            "AddFieldIfMissing",
        )
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual([d.missing_in_migrations for d in report.drifted], [["note"]])

    def test_helper_rebind_to_an_imported_operation_is_resolved(self) -> None:
        # ``class Op`` then ``from ... import AddField as Op`` exports the
        # import. Dropping that import leaves the migration's ``Op(...)``
        # unresolved, so ``note`` is reported missing.
        cases = (
            (
                "django",
                "class Op(migrations.AddField):\n"
                "    pass\n"
                "from django.db.migrations import AddField as Op\n",
                None,
            ),
            (
                "project",
                "class Op(migrations.AddField):\n"
                "    def state_forwards(self, app_label, state):\n"
                "        pass\n"
                "from helpers.real import Op\n",
                "class Op(migrations.AddField):\n    pass\n",
            ),
        )
        for label, helper, real in cases:
            with self.subTest(label=label):
                if real is not None:
                    target = self.root / "helpers" / "real.py"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    (target.parent / "__init__.py").touch()
                    target.write_text(HEADER + real, encoding="utf-8")
                report = self._drift_with_helper(helper, "from helpers.ops import Op", "Op")
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual(report.drifted, [])

    def test_rebind_after_operations_keeps_the_constructed_call(self) -> None:
        # The operations list already holds the class instance. A function
        # of the same name below Migration must not drop it. A function
        # written before the list is what the call runs, and that stays out.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        late = (
            HEADER
            + "class Op(migrations.AddField):\n"
            + "    pass\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + '    dependencies = [("blog", "0001_initial")]\n'
            + "    operations = [\n"
            + '        Op(model_name="post", name="note", field=None),\n'
            + "    ]\n\n\n"
            + "def Op(**kwargs):\n"
            + "    return None\n"
        )
        early = (
            HEADER
            + "class Op(migrations.AddField):\n"
            + "    pass\n\n\n"
            + "def Op(**kwargs):\n"
            + "    return None\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + '    dependencies = [("blog", "0001_initial")]\n'
            + "    operations = [\n"
            + '        Op(model_name="post", name="note", field=None),\n'
            + "    ]\n"
        )
        cases = (("after", late, []), ("before", early, [["note"]]))
        for label, source, missing in cases:
            with self.subTest(label=label):
                (self.migrations / "0002_note.py").write_text(source, encoding="utf-8")
                report = detect_drift(self.root, declared={"blog": {"post": {"title", "note"}}})
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_imported_noop_base_named_addfield_is_not_structural(self) -> None:
        # The local ``AddField`` is replaced by an import whose
        # ``state_forwards`` does nothing. ``class Op(AddField)`` must not
        # become structural just because the base is spelled AddField.
        # Django's own AddField, imported and subclassed, still adds the field.
        real = self.root / "helpers" / "real.py"
        real.parent.mkdir(parents=True, exist_ok=True)
        (real.parent / "__init__.py").touch()
        real.write_text(
            HEADER
            + "class AddField(migrations.AddField):\n"
            + "    def state_forwards(self, app_label, state):\n"
            + "        pass\n",
            encoding="utf-8",
        )
        shadowed = (
            "class AddField:\n"
            "    pass\n"
            "from helpers.real import AddField\n"
            "class Op(AddField):\n"
            "    pass\n"
        )
        django = (
            "from django.db.migrations import AddField\n"
            "class Op(AddField):\n"
            "    pass\n"
        )
        cases = (("imported-noop", shadowed, [["note"]]), ("django", django, []))
        for label, helper, missing in cases:
            with self.subTest(label=label):
                report = self._drift_with_helper(helper, "from helpers.ops import Op", "Op")
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    @unittest.skipIf(not _symlinks_supported(), "symlinks are not supported here")
    def test_symlinked_helper_path_is_counted_once(self) -> None:
        # ``blog/helpers`` is the project ``helpers`` package. An absolute
        # import is tried from both directories and both are the same file.
        # Counting it twice marked the operation ambiguous and dropped it.
        helper_dir = self.root / "helpers"
        helper_dir.mkdir()
        (helper_dir / "__init__.py").touch()
        (helper_dir / "ops.py").write_text(HEADER + self.ADD_FIELD_IF_MISSING, encoding="utf-8")
        self._link(self.root / "blog" / "helpers", helper_dir)
        report = self._drift_with_helper(
            None, "from helpers.ops import AddFieldIfMissing", "AddFieldIfMissing"
        )
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual(report.drifted, [])

    def test_module_level_aliases_are_valid_on_python_3_9(self) -> None:
        # ``str | None`` in a module-level assignment runs at import time.
        # Python 3.9 raises TypeError, so ``import orm_lens.drift`` dies
        # before any migration is read. ``from __future__ import annotations``
        # does not cover that assignment. The ``name: str | None`` on
        # ``_Imported`` is stored as a string and is not evaluated.
        import ast

        from orm_lens import drift as drift_module

        source = Path(drift_module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        bad: list[str] = []
        for node in tree.body:
            value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
            if value is None:
                continue
            if any(
                isinstance(child, ast.BinOp) and isinstance(child.op, ast.BitOr)
                for child in ast.walk(value)
            ):
                segment = ast.get_source_segment(source, node) or ""
                bad.append(segment.splitlines()[0])
        self.assertEqual(bad, [])

    def test_first_structural_name_binding_is_not_replayed_as_django(self) -> None:
        # A helper that only defines ``def AddField`` does not add the field.
        # The name was left out of the map, so lookup missed it and replay
        # fell back to Django's AddField. A plain assignment does the same.
        # ``AddField = migrations.AddField`` is that operation and still adds.
        cases = (
            ("function", "def AddField(**kwargs):\n    return None\n", [["note"]]),
            ("assignment", "AddField = None\n", [["note"]]),
            ("alias", "AddField = migrations.AddField\n", []),
        )
        for label, helper, missing in cases:
            with self.subTest(label=label):
                report = self._drift_with_helper(
                    helper, "from helpers.ops import AddField", "AddField"
                )
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_migrations_attribute_is_structural_only_for_django(self) -> None:
        # ``migrations.AddField`` is Django's operation only when that name is
        # bound to django.db.migrations. A helper that imports another module
        # under the same spelling does not add the field, for an alias or a
        # subclass. The real module still does, including ``import ... as``.
        custom = self.root / "helpers" / "custom_ops.py"
        custom.parent.mkdir(parents=True)
        (custom.parent / "__init__.py").touch()
        custom.write_text(
            HEADER
            + "class AddField(migrations.AddField):\n"
            + "    def state_forwards(self, app_label, state):\n"
            + "        pass\n",
            encoding="utf-8",
        )
        rebound = "from . import custom_ops as migrations\n"
        cases = (
            ("alias", rebound + "Op = migrations.AddField\n", [["note"]]),
            (
                "class",
                rebound + "class Op(migrations.AddField):\n    pass\n",
                [["note"]],
            ),
            ("django-alias", "Op = migrations.AddField\n", []),
            ("django-class", "class Op(migrations.AddField):\n    pass\n", []),
            (
                "import-as",
                "import django.db.migrations as migrations\nOp = migrations.AddField\n",
                [],
            ),
        )
        for label, helper, missing in cases:
            with self.subTest(label=label):
                report = self._drift_with_helper(helper, "from helpers.ops import Op", "Op")
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_alias_of_an_imported_django_operation_stays_structural(self) -> None:
        # ``AddField = DjangoAddField`` keeps the imported operation. Dropping
        # the import skips a real column. An alias of a class that overrides
        # state_forwards still adds nothing.
        real = self.root / "helpers" / "real.py"
        real.parent.mkdir(parents=True, exist_ok=True)
        (real.parent / "__init__.py").touch()
        real.write_text(
            HEADER
            + "class Noop(migrations.AddField):\n"
            + "    def state_forwards(self, app_label, state):\n"
            + "        pass\n",
            encoding="utf-8",
        )
        cases = (
            (
                "django",
                "from django.db.migrations import AddField as DjangoAddField\n"
                "AddField = DjangoAddField\n",
                [],
            ),
            (
                "noop",
                "from helpers.real import Noop as DjangoAddField\nAddField = DjangoAddField\n",
                [["note"]],
            ),
        )
        for label, helper, missing in cases:
            with self.subTest(label=label):
                report = self._drift_with_helper(
                    helper, "from helpers.ops import AddField", "AddField"
                )
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_first_binding_makes_an_absolute_import_ambiguous(self) -> None:
        # The nearer file defines a structural AddField. The other only
        # defines a function of that name. Both bind it, so neither replay
        # is safe. Counting only the class replayed the field.
        nearer = self.root / "blog" / "helpers" / "ops.py"
        nearer.parent.mkdir(parents=True)
        (nearer.parent / "__init__.py").touch()
        nearer.write_text(
            HEADER + "class AddField(migrations.AddField):\n    pass\n",
            encoding="utf-8",
        )
        report = self._drift_with_helper(
            "def AddField(**kwargs):\n    return None\n",
            "from helpers.ops import AddField",
            "AddField",
        )
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual([d.missing_in_migrations for d in report.drifted], [["note"]])

    def test_reading_every_operations_assignment_matches_main(self) -> None:
        # Every ``operations = [...]`` is replayed. A concatenation, an alias,
        # or a later rebinding does not drop the literal written above it, and
        # a list built inside ``if True`` is not what an import of that name
        # holds. The ``if True`` assignment below still sees ``STATE`` through
        # the literal written before the branch.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        note = 'migrations.AddField(model_name="post", name="note", field=None)'
        wrapper = "migrations.SeparateDatabaseAndState(state_operations=STATE)"
        concatenated = (
            "class Migration(migrations.Migration):\n"
            '    dependencies = [("blog", "0001_initial")]\n'
            f"    operations = [{note}]\n"
            "    operations = operations + []\n"
        )
        alias = (
            f"operations = [{note}]\n"
            "SAVED = operations\n\n\n"
            "class Migration(migrations.Migration):\n"
            '    dependencies = [("blog", "0001_initial")]\n'
            "    operations = SAVED\n"
        )
        rebound = (
            f"operations = [{note}]\n\n\n"
            "class Migration(migrations.Migration):\n"
            '    dependencies = [("blog", "0001_initial")]\n'
            "    operations = operations\n\n\n"
            "operations = []\n"
        )
        imported_state = (
            "class Migration(migrations.Migration):\n"
            '    dependencies = [("blog", "0001_initial")]\n'
            "    if True:\n"
            f"        STATE = [{note}]\n"
            "    from helpers.ops import STATE\n"
            f"    operations = [{wrapper}]\n"
        )
        class_if_true = (
            "class Migration(migrations.Migration):\n"
            '    dependencies = [("blog", "0001_initial")]\n'
            f"    STATE = [{note}]\n"
            f"    operations = [{wrapper}]\n"
            "    if True:\n"
            f"        operations = [{wrapper}]\n"
        )
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "ops.py").write_text(HEADER + "STATE = []\n", encoding="utf-8")
        declared = {"blog": {"post": {"title", "note"}}}
        cases = (
            ("concatenated", concatenated, []),
            ("alias", alias, []),
            ("rebound-after-class", rebound, []),
            ("imported-state", imported_state, [["note"]]),
            ("class-if-true", class_if_true, []),
        )
        for label, source, missing in cases:
            with self.subTest(label=label):
                (self.migrations / "0002_note.py").write_text(HEADER + source, encoding="utf-8")
                report = detect_drift(self.root, declared=declared)
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_state_list_in_an_executed_class_branch_is_replayed(self) -> None:
        # The literal before ``if True`` names ``STATE``. That assignment is
        # read, so note is added. ``STATE = []`` below it is a different list
        # and does not replace the one the wrapper already holds.
        (self.migrations / "0001_initial.py").write_text(
            HEADER
            + "class Migration(migrations.Migration):\n"
            + "    dependencies = []\n"
            + "    STATE = [\n"
            + '        migrations.AddField(model_name="post", name="note", field=None),\n'
            + "    ]\n"
            + "    if True:\n"
            + "        operations = [\n"
            + "            migrations.SeparateDatabaseAndState(state_operations=STATE),\n"
            + "        ]\n"
            + "    STATE = []\n",
            encoding="utf-8",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 1)
        self.assertEqual(state, {"post": {"note"}})

    def test_in_place_and_aliased_operations_keep_the_earlier_list(self) -> None:
        # ``operations += ...`` extends the list already assigned, and
        # ``operations = operations`` / ``SAVED = operations`` then
        # ``operations = SAVED`` keep it. A later literal replaces it.
        create = '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n'
        other = '        migrations.CreateModel(name="Other", fields=[("title", None)]),\n'
        augmented = (
            "class Migration(migrations.Migration):\n"
            "    dependencies = []\n"
            "    operations = [\n"
            f"{create}"
            "    ]\n"
            "    operations += [\n"
            '        migrations.AddField(model_name="post", name="note", field=None),\n'
            "    ]\n"
        )
        same = (
            "class Migration(migrations.Migration):\n"
            "    dependencies = []\n"
            "    operations = [\n"
            f"{create}"
            "    ]\n"
            "    operations = operations\n"
        )
        saved = (
            "class Migration(migrations.Migration):\n"
            "    dependencies = []\n"
            "    operations = [\n"
            f"{create}"
            "    ]\n"
            "    SAVED = operations\n"
            "    operations = SAVED\n"
        )
        replaced = (
            "class Migration(migrations.Migration):\n"
            "    dependencies = []\n"
            "    operations = [\n"
            f"{create}"
            "    ]\n"
            "    operations = [\n"
            f"{other}"
            "    ]\n"
        )
        cases = (
            ("augmented", augmented, {"post": {"title", "note"}}),
            ("same", same, {"post": {"title"}}),
            ("saved", saved, {"post": {"title"}}),
            ("replaced", replaced, {"other": {"title"}}),
        )
        for label, body, expected in cases:
            with self.subTest(label=label):
                (self.migrations / "0001_initial.py").write_text(
                    HEADER + body, encoding="utf-8"
                )
                state, replayed = replay_app(self.migrations)
                self.assertEqual(replayed, 1)
                self.assertEqual(state, expected)

    def test_circular_reexport_uses_the_binding_already_defined(self) -> None:
        # a defines Op, then re-exports it through b, while b imports Op
        # from a. Python binds b to the class a has already executed. A
        # cycle with nothing bound yet still resolves to no operation.
        defined = (
            "class Op(migrations.AddField):\n"
            "    pass\n"
            "from .b import Op\n"
        )
        cases = (
            ("defined", defined, []),
            ("not-yet-defined", "from .b import Op\n", [["note"]]),
        )
        for label, source, missing in cases:
            with self.subTest(label=label):
                helpers = self.root / "helpers"
                helpers.mkdir(exist_ok=True)
                (helpers / "__init__.py").touch()
                (helpers / "a.py").write_text(HEADER + source, encoding="utf-8")
                (helpers / "b.py").write_text(HEADER + "from .a import Op\n", encoding="utf-8")
                report = self._drift_with_helper(None, "from helpers.a import Op", "Op")
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_repeated_circular_lookup_resolves_the_established_binding(self) -> None:
        # c, a, and b sit in one package. c imports .a.Op, a defines Op and
        # then imports .b.Other as Op, and b imports .a.Op as Other. The two
        # .a.Op lookups share a key. The back edge still sees the class a
        # has already executed. Nothing bound yet stays unresolved.
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "b.py").write_text(
            HEADER + "from .a import Op as Other\n", encoding="utf-8"
        )
        (helpers / "c.py").write_text(HEADER + "from .a import Op\n", encoding="utf-8")
        defined = "class Op(migrations.AddField):\n    pass\nfrom .b import Other as Op\n"
        cases = (
            ("defined", defined, []),
            ("unbound", "from .b import Other as Op\n", [["note"]]),
        )
        for label, source, missing in cases:
            with self.subTest(label=label):
                (helpers / "a.py").write_text(HEADER + source, encoding="utf-8")
                report = self._drift_with_helper(None, "from helpers.c import Op", "Op")
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_operation_names_follow_python_scoping(self) -> None:
        """Circular helpers, qualified aliases, nested classes (#491, #501)."""
        add = '(model_name="post", name="note", field=None)'
        migration = "class Migration(migrations.Migration):\n    dependencies = [('blog', '0001_initial')]\n"
        replayed = {"post": {"title", "note"}}
        skipped = {"post": {"title"}}
        captured = {
            "a.py": HEADER
            + "class Op(migrations.AddField):\n    pass\n"
            + "from .b import Other\n"
            + "from django.db.migrations import RemoveField as Op\n",
            "b.py": "from .a import Op as Other\n",
            "d.py": "from .b import Other\n",
        }
        rebound = {
            "a.py": HEADER
            + "class Op(migrations.AddField):\n    pass\n"
            + "from .b import Other as Op\n",
            "b.py": "from .a import Op as Other\n",
            "c.py": "from .a import Op\n",
        }
        alias = "from . import custom_ops as migrations\nAddField = migrations.AddField\n"
        shadow = "    class Op:\n        def __init__(self, **kwargs):\n            pass\n"
        long_sum = " + ".join(["1"] * 1500)
        cases = (
            (
                "class captured by a circular import",
                captured,
                "from helpers.a import Other as First\nfrom helpers.d import Other\n",
                migration + f"    operations = [Other{add}]\n",
                replayed,
            ),
            (
                "imported from the capturing module",
                captured,
                "from helpers.a import Other as First\nfrom helpers.b import Other\n",
                migration + f"    operations = [Other{add}]\n",
                replayed,
            ),
            (
                "circular import back under the same name",
                rebound,
                "from helpers.c import Op\n",
                migration + f"    operations = [Op{add}]\n",
                replayed,
            ),
            (
                "two files define the captured class",
                {
                    "a.py": HEADER
                    + "class Op(migrations.AddField):\n    pass\n"
                    + "from .b import Other as Op\n",
                    "b.py": "from helpers.a import Op as Other\n",
                    "c.py": "from helpers.a import Op\n",
                    "helpers/__init__.py": "",
                    "helpers/a.py": HEADER + "class Op(migrations.AddField):\n    pass\n",
                },
                "from helpers.c import Op\nfrom helpers.b import Other\n",
                migration + f"    operations = [Other{add}]\n",
                skipped,
            ),
            (
                "qualified alias of a project class",
                {
                    "custom_ops.py": HEADER
                    + "class AddField(migrations.AddField):\n    pass\n",
                    "ops.py": alias,
                },
                "from helpers.ops import AddField\n",
                migration + f"    operations = [AddField{add}]\n",
                replayed,
            ),
            (
                "qualified alias of a class that skips state",
                {
                    "custom_ops.py": HEADER
                    + "class AddField(migrations.AddField):\n"
                    + "    def state_forwards(self, app_label, state):\n        pass\n",
                    "ops.py": alias,
                },
                "from helpers.ops import AddField\n",
                migration + f"    operations = [AddField{add}]\n",
                skipped,
            ),
            (
                "nested class reads the module name",
                {},
                "Op = migrations.AddField\n",
                migration
                + shadow
                + f"    class Holder:\n        operations = [Op{add}]\n"
                + "    operations = Holder.operations\n",
                replayed,
            ),
            (
                "class body reads its own name",
                {},
                "Op = migrations.AddField\n",
                migration + shadow + f"    operations = [Op{add}]\n",
                skipped,
            ),
            (
                "module alias through the package",
                {
                    "ops.py": "import django.db.migrations\n"
                    + "migrations = django.db.migrations\n"
                    + "class Op(migrations.AddField):\n    pass\n",
                },
                "from helpers.ops import Op\n",
                migration + f"    operations = [Op{add}]\n",
                replayed,
            ),
            (
                "state override in a branch that may run",
                {
                    "ops.py": HEADER
                    + "class Op(migrations.AddField):\n"
                    + "    if FLAG:\n"
                    + "        def state_forwards(self, app_label, state):\n"
                    + "            pass\n",
                },
                "from helpers.ops import Op\n",
                migration + f"    operations = [Op{add}]\n",
                skipped,
            ),
            (
                "long constant",
                {},
                f"TOTAL = {long_sum}\n",
                migration + f"    operations = [migrations.AddField{add}]\n",
                replayed,
            ),
        )
        helpers = self.root / "helpers"
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        for label, files, imports, body, expected in cases:
            with self.subTest(label=label):
                shutil.rmtree(helpers, ignore_errors=True)
                helpers.mkdir()
                (helpers / "__init__.py").touch()
                for name, text in files.items():
                    (helpers / name).parent.mkdir(exist_ok=True)
                    (helpers / name).write_text(text, encoding="utf-8")
                (self.migrations / "0002_note.py").write_text(
                    HEADER + imports + body, encoding="utf-8"
                )
                state, _ = replay_app(self.migrations)
                self.assertEqual(state, expected)

    def test_partial_circular_export_is_not_the_finished_export(self) -> None:
        # a binds Op, imports b while that class is what Op is, then rebinds
        # Op to RemoveField. b therefore holds the class. A later import of
        # the finished Op must remove, not add, and the back edge must still
        # add even if the finished export was resolved first. One cache entry
        # for both answers gets one of the two calls wrong. ``ghost`` starts
        # on the model: skipping RemoveField would leave it, and the two
        # orders would still match if the field had never been there.
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "a.py").write_text(
            HEADER
            + "class Op(migrations.AddField):\n"
            + "    pass\n"
            + "from .b import Other\n"
            + "from django.db.migrations import RemoveField as Op\n",
            encoding="utf-8",
        )
        (helpers / "b.py").write_text(HEADER + "from .a import Op as Other\n", encoding="utf-8")
        (helpers / "c.py").write_text(HEADER + "from .a import Op\n", encoding="utf-8")
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(\n'
            '            name="Post", fields=[("title", None), ("ghost", None)],\n'
            "        ),\n",
        )
        partial_first = (
            "from helpers.a import Other\n"
            "from helpers.c import Op as RemoveOp\n\n\n"
            "class Migration(migrations.Migration):\n"
            '    dependencies = [("blog", "0001_initial")]\n'
            "    operations = [\n"
            '        Other(model_name="post", name="extra", field=None),\n'
            '        RemoveOp(model_name="post", name="ghost"),\n'
            "    ]\n"
        )
        final_first = (
            "from helpers.c import Op as RemoveOp\n"
            "from helpers.a import Other\n\n\n"
            "class Migration(migrations.Migration):\n"
            '    dependencies = [("blog", "0001_initial")]\n'
            "    operations = [\n"
            '        RemoveOp(model_name="post", name="ghost"),\n'
            '        Other(model_name="post", name="extra", field=None),\n'
            "    ]\n"
        )
        for label, body in (("partial-first", partial_first), ("final-first", final_first)):
            with self.subTest(label=label):
                (self.migrations / "0002_note.py").write_text(HEADER + body, encoding="utf-8")
                state, replayed = replay_app(self.migrations)
                self.assertEqual(replayed, 2)
                self.assertEqual(state, {"post": {"title", "extra"}})

    def test_unrelated_import_keeps_a_captured_helper_export(self) -> None:
        # a.Other is the AddField class b captured. d imports that same
        # export. Loading d must not re-read a.Op's finished RemoveField
        # over b.Other. A direct use of a.Op still removes.
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "a.py").write_text(
            HEADER
            + "class Op(migrations.AddField):\n"
            + "    pass\n"
            + "from .b import Other\n"
            + "from django.db.migrations import RemoveField as Op\n",
            encoding="utf-8",
        )
        (helpers / "b.py").write_text(HEADER + "from .a import Op as Other\n", encoding="utf-8")
        (helpers / "d.py").write_text(HEADER + "from .b import Other\n", encoding="utf-8")
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        (self.migrations / "0002_note.py").write_text(
            HEADER
            + "from helpers.a import Other as Captured\n"
            + "from helpers.d import Other as Again\n"
            + "from helpers.a import Op as Finished\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + '    dependencies = [("blog", "0001_initial")]\n'
            + "    operations = [\n"
            + '        Captured(model_name="post", name="extra", field=None),\n'
            + '        Again(model_name="post", name="kept", field=None),\n'
            + '        migrations.AddField(model_name="post", name="ghost", field=None),\n'
            + '        Finished(model_name="post", name="ghost", field=None),\n'
            + "    ]\n",
            encoding="utf-8",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 2)
        self.assertEqual(state, {"post": {"title", "extra", "kept"}})

    def test_equivalent_import_spelling_keeps_a_captured_export(self) -> None:
        # Resolving Captured records b.Other under the relative import a
        # executed. ``from helpers.b import Other`` is that same export, not
        # a second lookup that follows the finished a.Op and removes. A
        # direct read of a.Op is still RemoveField.
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "a.py").write_text(
            HEADER
            + "class Op(migrations.AddField):\n"
            + "    pass\n"
            + "from .b import Other\n"
            + "from django.db.migrations import RemoveField as Op\n",
            encoding="utf-8",
        )
        (helpers / "b.py").write_text(HEADER + "from .a import Op as Other\n", encoding="utf-8")
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        (self.migrations / "0002_note.py").write_text(
            HEADER
            + "from helpers.a import Other as Captured\n"
            + "from helpers.b import Other as Again\n"
            + "from helpers.a import Op as Finished\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + '    dependencies = [("blog", "0001_initial")]\n'
            + "    operations = [\n"
            + '        Captured(model_name="post", name="extra", field=None),\n'
            + '        Again(model_name="post", name="kept", field=None),\n'
            + '        migrations.AddField(model_name="post", name="ghost", field=None),\n'
            + '        Finished(model_name="post", name="ghost", field=None),\n'
            + "    ]\n",
            encoding="utf-8",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 2)
        self.assertEqual(state, {"post": {"title", "extra", "kept"}})

    def test_assignment_after_circular_import_keeps_the_captured_class(self) -> None:
        # a defines Op, imports b while that class is current, then assigns
        # Op = migrations.RemoveField. b captured the class. The final
        # binding is an operation, not an import, and the back edge still
        # has to replay the class. The finished Op removes.
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "a.py").write_text(
            HEADER
            + "class Op(migrations.AddField):\n"
            + "    pass\n"
            + "from .b import Other\n"
            + "Op = migrations.RemoveField\n",
            encoding="utf-8",
        )
        (helpers / "b.py").write_text(HEADER + "from .a import Op as Other\n", encoding="utf-8")
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        (self.migrations / "0002_note.py").write_text(
            HEADER
            + "from helpers.a import Other\n"
            + "from helpers.a import Op as Finished\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + '    dependencies = [("blog", "0001_initial")]\n'
            + "    operations = [\n"
            + '        Other(model_name="post", name="extra", field=None),\n'
            + '        migrations.AddField(model_name="post", name="ghost", field=None),\n'
            + '        Finished(model_name="post", name="ghost", field=None),\n'
            + "    ]\n",
            encoding="utf-8",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 2)
        self.assertEqual(state, {"post": {"title", "extra"}})

    def test_helper_base_through_a_module_alias_is_replayed(self) -> None:
        # custom_ops.AddField subclasses Django's AddField and does not
        # override state. The helper imports that module as ``migrations``
        # and subclasses ``migrations.AddField``. That subclass still adds
        # note. Treating the base as unrelated reports the field missing.
        custom = self.root / "helpers" / "custom_ops.py"
        custom.parent.mkdir(parents=True)
        (custom.parent / "__init__.py").touch()
        custom.write_text(
            HEADER + "class AddField(migrations.AddField):\n    pass\n",
            encoding="utf-8",
        )
        helper = (
            "from . import custom_ops as migrations\n"
            "class Op(migrations.AddField):\n"
            "    pass\n"
        )
        report = self._drift_with_helper(helper, "from helpers.ops import Op", "Op")
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual([d.missing_in_migrations for d in report.drifted], [])

    def test_renamed_django_migrations_import_keeps_an_operation_alias(self) -> None:
        # ``migrations`` is not the only spelling of django.db.migrations.
        # ``AddField = dm.AddField`` and ``class Op(dm.AddField)`` both add
        # the field.
        cases = (
            (
                "alias",
                "from django.db import migrations as dm\nAddField = dm.AddField\n",
                "AddField",
            ),
            (
                "class",
                "from django.db import migrations as dm\nclass Op(dm.AddField):\n    pass\n",
                "Op",
            ),
        )
        for label, helper, call in cases:
            with self.subTest(label=label):
                report = self._drift_with_helper(
                    helper, f"from helpers.ops import {call}", call
                )
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], [])

    def test_circular_helpers_called_in_reverse_import_order_keep_the_field(self) -> None:
        # a defines a structural Op, then imports b.Other as Op. b imports
        # a.Op as Other. The migration imports a before b, so both names are
        # that class. Calling B before A must not skip the addition.
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "a.py").write_text(
            HEADER
            + "class Op(migrations.AddField):\n"
            + "    pass\n"
            + "from .b import Other as Op\n",
            encoding="utf-8",
        )
        (helpers / "b.py").write_text(
            HEADER + "from .a import Op as Other\n",
            encoding="utf-8",
        )
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        orders = {
            "b-first": (
                '        B(model_name="post", name="extra", field=None),\n'
                '        A(model_name="post", name="note", field=None),\n'
            ),
            "a-first": (
                '        A(model_name="post", name="note", field=None),\n'
                '        B(model_name="post", name="extra", field=None),\n'
            ),
        }
        for label, calls in orders.items():
            with self.subTest(label=label):
                (self.migrations / "0002_note.py").write_text(
                    HEADER
                    + "from helpers.a import Op as A\n"
                    + "from helpers.b import Other as B\n\n\n"
                    + "class Migration(migrations.Migration):\n"
                    + '    dependencies = [("blog", "0001_initial")]\n'
                    + "    operations = [\n"
                    + calls
                    + "    ]\n",
                    encoding="utf-8",
                )
                state, replayed = replay_app(self.migrations)
                self.assertEqual(replayed, 2)
                self.assertEqual(state, {"post": {"title", "extra", "note"}})

    def test_dead_list_does_not_replay_a_helper_imported_under_if_true(self) -> None:
        # The import runs. The list in ``if False`` does not, and the empty
        # list below replaces it anyway, so neither call adds its field.
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "ops.py").write_text(
            HEADER + "class Op(migrations.AddField):\n    pass\n",
            encoding="utf-8",
        )
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        (self.migrations / "0002_note.py").write_text(
            HEADER
            + "if True:\n"
            + "    from helpers.ops import Op\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + '    dependencies = [("blog", "0001_initial")]\n'
            + "    if False:\n"
            + "        operations = [\n"
            + '            Op(model_name="post", name="note", field=None),\n'
            + '            migrations.AddField(model_name="post", name="slug", field=None),\n'
            + "        ]\n"
            + "    operations = []\n",
            encoding="utf-8",
        )
        report = detect_drift(
            self.root, declared={"blog": {"post": {"title", "note", "slug"}}}
        )
        self.assertEqual(report.migrations_replayed, 2)
        self.assertEqual(
            [d.missing_in_migrations for d in report.drifted], [["note", "slug"]]
        )

    def test_first_concatenation_replays_lists_in_source_order(self) -> None:
        # note exists on 0001. The class removes it, then adds it back, and
        # ``operations = FIRST + operations`` is that order. RemoveNote is
        # imported under ``if True``, so the removal is replayable, and it
        # has to run before the addition.
        helpers = self.root / "helpers"
        helpers.mkdir()
        (helpers / "__init__.py").touch()
        (helpers / "ops.py").write_text(
            HEADER + "class RemoveNote(migrations.RemoveField):\n    pass\n",
            encoding="utf-8",
        )
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(\n'
            '            name="Post", fields=[("title", None), ("note", None), ("old", None)],\n'
            "        ),\n",
        )
        (self.migrations / "0002_note.py").write_text(
            HEADER
            + "if True:\n"
            + "    from helpers.ops import RemoveNote\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + '    dependencies = [("blog", "0001_initial")]\n'
            + "    if True:\n"
            + "        operations = [\n"
            + '            RemoveNote(model_name="post", name="note"),\n'
            + '            RemoveNote(model_name="post", name="old"),\n'
            + "        ]\n"
            + "        FIRST = operations\n"
            + "    operations = [\n"
            + '        migrations.AddField(model_name="post", name="note", field=None),\n'
            + "    ]\n"
            + "    operations = FIRST + operations\n",
            encoding="utf-8",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 2)
        self.assertEqual(state, {"post": {"title", "note"}})

    def test_rename_model_carries_the_fields(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        self._write(
            "0002_x.py",
            '        migrations.RenameModel(old_name="Post", new_name="Article"),\n',
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"article": {"title"}})

    def test_state_operations_inside_a_wrapper_are_replayed(self) -> None:
        # Django builds project state from `state_operations`; the wrapper is
        # how a model moves between apps without touching the table, so what
        # it contains has to count as migrated.
        self._write(
            "0001_initial.py",
            "        migrations.SeparateDatabaseAndState(\n"
            "            state_operations=[\n"
            '                migrations.CreateModel(name="Entry", fields=[\n'
            '                    ("action", None), ("message", None),\n'
            "                ]),\n"
            "            ],\n"
            "            database_operations=[],\n"
            "        ),\n",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"entry": {"action", "message"}})

    def test_state_operations_are_read_positionally(self) -> None:
        # SeparateDatabaseAndState(database_operations, state_operations).
        self._write(
            "0001_initial.py",
            "        migrations.SeparateDatabaseAndState(\n"
            "            [],\n"
            "            [migrations.CreateModel(name='Entry', fields=[('action', None)])],\n"
            "        ),\n",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"entry": {"action"}})

    def test_run_sql_state_operations_keyword_are_replayed(self) -> None:
        # `RunSQL(..., state_operations=[...])` tells Django what the raw SQL
        # changed, exactly like the wrapper does.
        self._write(
            "0001_initial.py",
            "        migrations.CreateModel(\n"
            '            name="Order", fields=[("code", None), ("old", None)],\n'
            "        ),\n",
        )
        self._write(
            "0002_drop_old.py",
            "        migrations.RunSQL(\n"
            '            "ALTER TABLE shop_order DROP COLUMN old",\n'
            '            state_operations=[migrations.RemoveField("order", "old")],\n'
            "        ),\n",
            deps='[("blog", "0001_initial")]',
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"order": {"code"}})

    def test_run_sql_state_operations_are_read_positionally(self) -> None:
        # RunSQL(sql, reverse_sql, state_operations): third positional argument.
        self._write(
            "0001_initial.py",
            "        migrations.CreateModel(\n"
            '            name="Order", fields=[("code", None), ("old", None)],\n'
            "        ),\n",
        )
        self._write(
            "0002_drop_old.py",
            "        migrations.RunSQL(\n"
            '            "ALTER TABLE shop_order DROP COLUMN old",\n'
            "            migrations.RunSQL.noop,\n"
            '            [migrations.RemoveField("order", "old")],\n'
            "        ),\n",
            deps='[("blog", "0001_initial")]',
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"order": {"code"}})

    def test_run_sql_without_state_operations_does_not_change_state(self) -> None:
        self._write(
            "0001_initial.py",
            "        migrations.CreateModel(\n"
            '            name="Order", fields=[("code", None), ("old", None)],\n'
            "        ),\n",
        )
        self._write(
            "0002_sql_only.py",
            '        migrations.RunSQL("ALTER TABLE shop_order DROP COLUMN old"),\n'
            '        migrations.RunSQL("SELECT 1", migrations.RunSQL.noop),\n',
            deps='[("blog", "0001_initial")]',
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"order": {"code", "old"}})

    def test_run_sql_state_operations_clear_drift(self) -> None:
        # The repro from #454: a column dropped with raw SQL plus a matching
        # `RemoveField` state operation is not "migrated but no longer declared".
        self._write(
            "0001_initial.py",
            "        migrations.CreateModel(\n"
            '            name="Order", fields=[("code", None), ("old", None)],\n'
            "        ),\n",
        )
        self._write(
            "0002_drop_old.py",
            "        migrations.RunSQL(\n"
            '            "ALTER TABLE blog_order DROP COLUMN old",\n'
            '            state_operations=[migrations.RemoveField("order", "old")],\n'
            "        ),\n",
            deps='[("blog", "0001_initial")]',
        )
        report = detect_drift(self.root, declared={"blog": {"order": {"code"}}})
        self.assertEqual(report.drifted, [])

    def test_database_operations_do_not_change_state(self) -> None:
        # `database_operations` are SQL-only; Django's state never sees them.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        self._write(
            "0002_x.py",
            "        migrations.SeparateDatabaseAndState(\n"
            "            state_operations=[],\n"
            "            database_operations=[\n"
            '                migrations.RenameModel(old_name="Post", new_name="Article"),\n'
            "            ],\n"
            "        ),\n",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"post": {"title"}})

    def test_state_operations_bound_to_a_module_level_name_are_replayed(self) -> None:
        # Hand-written migrations hoist a shared list into a constant; the
        # wrapper still has to be followed through the name.
        (self.migrations / "0001_initial.py").write_text(
            HEADER
            + "STATE_OPERATIONS = [\n"
            + "    migrations.CreateModel(name='Entry', fields=[('action', None)]),\n"
            + "]\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + "    dependencies = []\n"
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(\n"
            + "            state_operations=STATE_OPERATIONS,\n"
            + "        ),\n"
            + "    ]\n",
            encoding="utf-8",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"entry": {"action"}})

    def test_state_operations_bound_to_a_class_level_name_are_replayed(self) -> None:
        # Django's own docs put the shared list on the Migration class rather
        # than at module level, so the name is only bound inside the class body.
        (self.migrations / "0001_initial.py").write_text(
            HEADER
            + "class Migration(migrations.Migration):\n"
            + "    dependencies = []\n"
            + "    state_operations = [\n"
            + "        migrations.CreateModel(name='Entry', fields=[('action', None)]),\n"
            + "    ]\n"
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(\n"
            + "            state_operations=state_operations,\n"
            + "        ),\n"
            + "    ]\n",
            encoding="utf-8",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"entry": {"action"}})

    def test_state_operations_ignore_a_class_level_name_bound_again_below(self) -> None:
        # `state_operations=STATE` keeps the list STATE named at that point; a
        # later `STATE = []` (bound to keep it away from the next migration in
        # the same class) is a different object by then. Reading the last
        # binding replayed the empty list, dropped the model, and that read as
        # drift on a project Django sees no drift on.
        (self.migrations / "0001_initial.py").write_text(
            HEADER
            + "class Migration(migrations.Migration):\n"
            + "    dependencies = []\n"
            + "    STATE = [\n"
            + "        migrations.CreateModel(name='Entry', fields=[('action', None)]),\n"
            + "    ]\n"
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(state_operations=STATE),\n"
            + "    ]\n"
            + "    STATE = []\n",
            encoding="utf-8",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"entry": {"action"}})

    def test_state_operations_rebinding_to_an_empty_list_is_not_replayed(self) -> None:
        # `STATE = EMPTY` replaces the class name before the wrapper reads it,
        # so Python hands the wrapper an empty list. Keeping the first binding
        # replays a model Django never sees, which reads as false drift.
        (self.migrations / "0001_initial.py").write_text(
            HEADER
            + "class Migration(migrations.Migration):\n"
            + "    dependencies = []\n"
            + "    STATE = [\n"
            + "        migrations.CreateModel(name='Entry', fields=[('action', None)]),\n"
            + "    ]\n"
            + "    EMPTY = []\n"
            + "    STATE = EMPTY\n"
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(state_operations=STATE),\n"
            + "    ]\n",
            encoding="utf-8",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {})

    def test_state_operations_rebinding_to_a_call_shadows_the_module_name(self) -> None:
        # A class body that rebinds the name to something unresolvable still
        # shadows a module-level list of the same spelling for the rest of the
        # body. Falling back to the module binding replays operations the
        # wrapper never received.
        (self.migrations / "0001_initial.py").write_text(
            HEADER
            + "STATE_OPS = [\n"
            + "    migrations.CreateModel(name='Entry', fields=[('action', None)]),\n"
            + "]\n\n\n"
            + "class Migration(migrations.Migration):\n"
            + "    dependencies = []\n"
            + "    STATE_OPS = build_state_operations()\n"
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(state_operations=STATE_OPS),\n"
            + "    ]\n",
            encoding="utf-8",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {})

    def test_state_operations_nested_wrappers_resolve_where_they_were_built(self) -> None:
        # The second STATE captures the first list. Resolving the inner name
        # against the final mapping finds the outer list instead and recurses
        # into it forever.
        (self.migrations / "0001_initial.py").write_text(
            HEADER
            + "class Migration(migrations.Migration):\n"
            + "    dependencies = []\n"
            + "    STATE = [\n"
            + "        migrations.CreateModel(name='Entry', fields=[('action', None)]),\n"
            + "    ]\n"
            + "    STATE = [\n"
            + "        migrations.SeparateDatabaseAndState(state_operations=STATE),\n"
            + "    ]\n"
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(state_operations=STATE),\n"
            + "    ]\n",
            encoding="utf-8",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"entry": {"action"}})

    def test_state_operations_alias_replays_the_list_it_points_at(self) -> None:
        # `COPY = STATE` is the same list object, so a wrapper reading COPY
        # replays what STATE held when COPY was bound.
        (self.migrations / "0001_initial.py").write_text(
            HEADER
            + "class Migration(migrations.Migration):\n"
            + "    dependencies = []\n"
            + "    STATE = [\n"
            + "        migrations.CreateModel(name='Entry', fields=[('action', None)]),\n"
            + "    ]\n"
            + "    COPY = STATE\n"
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(state_operations=COPY),\n"
            + "    ]\n",
            encoding="utf-8",
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"entry": {"action"}})

    def test_named_state_list_keeps_the_bindings_it_was_built_with(self) -> None:
        # STATE is built while Op subclasses AddField. The Migration class
        # then defines a no-op Op and passes STATE through
        # SeparateDatabaseAndState. The instance already constructed is the
        # structural one. An inline list is built in the class, so the no-op
        # is what that call runs.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        module_op = "class Op(migrations.AddField):\n    pass\n\n\n"
        shadow = (
            "class Migration(migrations.Migration):\n"
            '    dependencies = [("blog", "0001_initial")]\n'
            "    class Op(migrations.AddField):\n"
            "        def state_forwards(self, app_label, state):\n"
            "            pass\n"
        )
        named = (
            module_op
            + "STATE = [\n"
            + '    Op(model_name="post", name="note", field=None),\n'
            + "]\n\n\n"
            + shadow
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(state_operations=STATE),\n"
            + "    ]\n"
        )
        inline = (
            module_op
            + shadow
            + "    operations = [\n"
            + "        migrations.SeparateDatabaseAndState(\n"
            + "            state_operations=[\n"
            + '                Op(model_name="post", name="note", field=None),\n'
            + "            ],\n"
            + "        ),\n"
            + "    ]\n"
        )
        cases = (("named", named, []), ("inline", inline, [["note"]]))
        for label, source, missing in cases:
            with self.subTest(label=label):
                (self.migrations / "0002_note.py").write_text(HEADER + source, encoding="utf-8")
                report = detect_drift(self.root, declared={"blog": {"post": {"title", "note"}}})
                self.assertEqual(report.migrations_replayed, 2)
                self.assertEqual([d.missing_in_migrations for d in report.drifted], missing)

    def test_delete_model_drops_it(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        self._write("0002_x.py", '        migrations.DeleteModel(name="Post"),\n')
        self.assertEqual(replay_app(self.migrations)[0], {})

    # --- positional arguments (#303) --------------------------------------
    # `makemigrations` writes keywords, but hand-written migrations pass the
    # same values positionally. Django binds them by signature, so the replay
    # has to as well or whole operations silently vanish and read as drift.

    def test_positional_operation_arguments(self) -> None:
        self._write(
            "0001_initial.py",
            "        migrations.CreateModel(\n"
            '            "Post", [("id", None), ("title", None), ("legacy", None)],\n'
            "        ),\n",
        )
        self._write(
            "0002_x.py",
            '        migrations.AddField("post", "slug", models.CharField(max_length=1)),\n'
            '        migrations.RemoveField("post", "legacy"),\n'
            '        migrations.RenameField("post", "title", "headline"),\n',
        )
        state, _ = replay_app(self.migrations)
        self.assertEqual(state, {"post": {"slug", "headline"}})

    def test_positional_delete_and_rename_model(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel("Post", [("title", None)]),\n',
        )
        self._write("0002_x.py", '        migrations.RenameModel("Post", "Article"),\n')
        self.assertEqual(replay_app(self.migrations)[0], {"article": {"title"}})
        self._write("0003_x.py", '        migrations.DeleteModel("Article"),\n')
        self.assertEqual(replay_app(self.migrations)[0], {})

    def test_alter_field_changes_nothing_structural(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        self._write(
            "0002_x.py",
            '        migrations.AlterField(model_name="post", name="title",'
            " field=models.TextField()),\n",
        )
        self.assertEqual(replay_app(self.migrations)[0], {"post": {"title"}})

    def test_migrations_apply_in_numeric_order(self) -> None:
        # 0010 must land after 0002, which string sorting would get wrong.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        self._write(
            "0002_add.py",
            '        migrations.AddField(model_name="post", name="slug",'
            " field=None),\n",
        )
        self._write(
            "0010_drop.py",
            '        migrations.RemoveField(model_name="post", name="slug"),\n',
        )
        self.assertEqual(replay_app(self.migrations)[0], {"post": {"title"}})

    def test_hand_renamed_migration_keeps_its_place(self) -> None:
        # Django loads any module in the package, so `0001b_` is a real
        # migration. It has to replay *after* `0001_initial`: sorting it as -1
        # puts it first and the CreateModel that follows resets the field set.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="CachedFile", fields=['
            '("filename", None)]),\n',
        )
        self._write(
            "0001b_add_session_key.py",
            '        migrations.AddField(model_name="cachedfile",'
            ' name="session_key", field=models.TextField(null=True)),\n',
            deps="[('blog', '0001_initial')]",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 2)
        self.assertEqual(state, {"cachedfile": {"filename", "session_key"}})

    def test_dependency_only_name_replays_after_its_parent(self) -> None:
        # `add_slug.py` has no numeric prefix at all — Django applies it where
        # its `dependencies` say, which is after `0001_initial`. Applying it
        # first added the field to an empty state that CreateModel then reset.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        self._write(
            "add_slug.py",
            '        migrations.AddField(model_name="post", name="slug",'
            " field=models.SlugField()),\n",
            deps="[('blog', '0001_initial')]",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 2)
        self.assertEqual(state, {"post": {"title", "slug"}})

    def test_cross_app_dependency_is_not_a_local_edge(self) -> None:
        # `0001_initial` depends on `other/add_slug`, an app that is not this
        # one; `add_slug.py` here merely shares the name. Matching on the name
        # alone turned that into a local edge and, with `add_slug` depending on
        # `0001_initial` back, a cycle whose fallback put `add_slug` first —
        # where the later CreateModel reset its field.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
            deps="[('other', 'add_slug')]",
        )
        self._write(
            "add_slug.py",
            '        migrations.AddField(model_name="post", name="slug",'
            " field=models.SlugField()),\n",
            deps="[('blog', '0001_initial')]",
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 2)
        self.assertEqual(state, {"post": {"title", "slug"}})

    def test_helper_module_without_migration_class_is_not_replayed(self) -> None:
        # `MIGRATION_FILENAME_RE` now accepts any module Django would import,
        # which also picks up constants/mixins. They are not migrations and
        # must not count towards `replayed`.
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        (self.migrations / "constants.py").write_text(
            "FIELDS = ('title',)\n", encoding="utf-8"
        )
        state, replayed = replay_app(self.migrations)
        self.assertEqual(replayed, 1)
        self.assertEqual(state, {"post": {"title"}})

    def test_unparseable_migration_is_skipped_not_fatal(self) -> None:
        self._write(
            "0001_initial.py",
            '        migrations.CreateModel(name="Post", fields=[("title", None)]),\n',
        )
        (self.migrations / "0002_broken.py").write_text("def (((", encoding="utf-8")
        state, replayed = replay_app(self.migrations)
        # One bad file must not blank out the app's state.
        self.assertEqual(state, {"post": {"title"}})
        self.assertEqual(replayed, 1)


class DetectDriftTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        migrations = self.root / "blog" / "migrations"
        migrations.mkdir(parents=True)
        (migrations / "0001_initial.py").write_text(
            _migration(
                '        migrations.CreateModel(name="Post", fields=[\n'
                '            ("id", None), ("title", None),\n'
                "        ]),\n"
            ),
            encoding="utf-8",
        )

    def _detect(self, declared: dict) -> DriftReport:
        return detect_drift(self.root, declared=declared)

    def test_model_created_inside_a_wrapper_reports_no_drift(self) -> None:
        # A model moved between apps (or created without touching the table)
        # lives in `state_operations`; drift must see it like Django does.
        audit = self.root / "audit" / "migrations"
        audit.mkdir(parents=True)
        (audit / "0001_initial.py").write_text(
            _migration(
                "        migrations.SeparateDatabaseAndState(\n"
                "            state_operations=[\n"
                '                migrations.CreateModel(name="Entry", fields=[\n'
                '                    ("id", None), ("action", None), ("message", None),\n'
                "                ]),\n"
                "            ],\n"
                "        ),\n"
            ),
            encoding="utf-8",
        )
        report = self._detect(
            {
                "blog": {"post": {"id", "title"}},
                "audit": {"entry": {"id", "action", "message"}},
            }
        )
        self.assertEqual(report.drifted, [])

    def test_positional_delete_and_remove_field_report_no_drift(self) -> None:
        # Issue #303: the models were moved to another app by hand-written
        # migrations using positional arguments. A dropped DeleteModel leaves
        # the stale model in the replayed state, and a dropped RemoveField
        # leaves its field behind — two false "migrated but undeclared" rows.
        move = self.root / "blog" / "migrations" / "0002_move.py"
        move.write_text(
            _migration(
                "        migrations.SeparateDatabaseAndState(\n"
                "            database_operations=[],\n"
                "            state_operations=[\n"
                '                migrations.DeleteModel("Network"),\n'
                "            ],\n"
                "        ),\n"
                '        migrations.RemoveField("post", "title"),\n',
                '[("blog", "0001_initial")]',
            ),
            encoding="utf-8",
        )
        report = self._detect({"blog": {"post": set()}})
        self.assertEqual(report.drifted, [])

    def test_matching_schema_reports_no_drift(self) -> None:
        report = self._detect({"blog": {"post": {"id", "title"}}})
        self.assertEqual(report.drifted, [])
        self.assertEqual(report.blocking_count, 0)
        self.assertIn("no drift", format_drift(report))

    def test_inheritance_parent_links_match_the_migrated_schema(self) -> None:
        blog = self.root / "blog"
        (blog / "models.py").write_text(
            "from django.db import models\n\n"
            "class Post(models.Model):\n"
            "    title = models.CharField(max_length=100)\n\n"
            "class PublishedPost(Post):\n"
            "    summary = models.TextField()\n\n"
            "class EditedPost(Post):\n"
            "    parent = models.OneToOneField(Post, models.CASCADE, parent_link=True)\n\n"
            "class AbstractPost(models.Model):\n"
            "    notes = models.TextField()\n"
            "    class Meta:\n"
            "        abstract = True\n\n"
            "class LocalPost(AbstractPost):\n"
            "    pass\n\n"
            "class ProxyPost(Post):\n"
            "    class Meta:\n"
            "        proxy = True\n\n"
            "class NestedProxyPost(ProxyPost):\n"
            "    class Meta:\n"
            "        proxy = True\n\n"
            "class FeaturedPost(NestedProxyPost):\n"
            "    pass\n",
            encoding="utf-8",
        )
        (blog / "migrations" / "0002_post_types.py").write_text(
            _migration(
                '        migrations.CreateModel(name="PublishedPost", fields=[\n'
                '            ("post_ptr", models.OneToOneField(to="blog.post", parent_link=True)),\n'
                '            ("summary", models.TextField()),\n'
                '        ], bases=("blog.post",)),\n'
                '        migrations.CreateModel(name="EditedPost", fields=[("parent", None)]),\n'
                '        migrations.CreateModel(name="LocalPost", fields=[("notes", None)]),\n'
                '        migrations.CreateModel(name="ProxyPost", fields=[], options={"proxy": True}),\n'
                '        migrations.CreateModel(name="NestedProxyPost", fields=[], options={"proxy": True}),\n'
                '        migrations.CreateModel(name="FeaturedPost", fields=[\n'
                '            ("post_ptr", models.OneToOneField(to="blog.post", parent_link=True)),\n'
                '        ], bases=("blog.nestedproxypost",)),\n',
                '[("blog", "0001_initial")]',
            ),
            encoding="utf-8",
        )

        self.assertEqual(detect_drift(self.root).drifted, [])

    def test_parent_link_through_abstract_classes(self) -> None:
        blog = self.root / "blog"
        (blog / "models.py").write_text(
            "from django.db import models\n\n"
            "class Status(models.Model):\n"
            "    content = models.TextField()\n"
            "\n"
            "class BookStatus(Status):\n"
            "    book = models.CharField(max_length=100)\n"
            "    class Meta:\n"
            "        abstract = True\n"
            "\n"
            "class RatedStatus(BookStatus):\n"
            "    class Meta:\n"
            "        abstract = True\n"
            "\n"
            "class Comment(BookStatus):\n"
            "    pass\n"
            "\n"
            "class Review(RatedStatus):\n"
            "    pass\n"
            "\n"
            "class TimeStamped(models.Model):\n"
            "    created = models.DateTimeField()\n"
            "    class Meta:\n"
            "        abstract = True\n"
            "\n"
            "class Note(TimeStamped):\n"
            "    pass\n",
            encoding="utf-8",
        )

        models = {
            model.name: model
            for app in scan_workspace(str(self.root)).apps
            for model in app.models
        }
        self.assertEqual(models["Comment"].implicit_parent_links, {"status_ptr"})
        self.assertEqual(models["Review"].implicit_parent_links, {"status_ptr"})
        self.assertEqual(models["Note"].implicit_parent_links, set())

    def test_explicit_parent_link_uses_effective_meta_app_label(self) -> None:
        blog = self.root / "blog"
        (blog / "models.py").write_text(
            "from django.db import models\n\n"
            "class Parent(models.Model):\n"
            "    class Meta:\n"
            "        app_label = 'effective'\n\n"
            "class Child(Parent):\n"
            "    parent_link = models.OneToOneField(\n"
            "        'effective.Parent', on_delete=models.CASCADE, parent_link=True\n"
            "    )\n\n"
            "class LocalParent(models.Model):\n"
            "    pass\n\n"
            "class LocalChild(LocalParent):\n"
            "    local_link = models.OneToOneField(\n"
            "        'LocalParent', on_delete=models.CASCADE, parent_link=True\n"
            "    )\n\n"
            "class PlainParent(models.Model):\n"
            "    pass\n\n"
            "class PlainChild(PlainParent):\n"
            "    pass\n",
            encoding="utf-8",
        )

        models = {
            model.name: model
            for app in scan_workspace(str(self.root)).apps
            for model in app.models
        }
        self.assertEqual(models["Child"].implicit_parent_links, set())
        self.assertEqual(models["LocalChild"].implicit_parent_links, set())
        self.assertEqual(models["PlainChild"].implicit_parent_links, {"plainparent_ptr"})

    def test_explicit_parent_link_uses_literal_app_config_label(self) -> None:
        labelled = self.root / "labelled"
        labelled.mkdir()
        (labelled / "apps.py").write_text(
            "from django.apps import AppConfig\n\n"
            "class LabelledConfig(AppConfig):\n"
            "    name = 'labelled'\n"
            "    label = 'effective'\n",
            encoding="utf-8",
        )
        (labelled / "models.py").write_text(
            "from django.db import models\n\n"
            "class Parent(models.Model):\n"
            "    pass\n\n"
            "class Child(Parent):\n"
            "    parent_link = models.OneToOneField(\n"
            "        'effective.Parent', on_delete=models.CASCADE, parent_link=True\n"
            "    )\n\n"
            "class LocalChild(Parent):\n"
            "    local_link = models.OneToOneField(\n"
            "        'Parent', on_delete=models.CASCADE, parent_link=True\n"
            "    )\n\n"
            "class MetaParent(models.Model):\n"
            "    class Meta:\n"
            "        app_label = 'meta_effective'\n\n"
            "class MetaChild(MetaParent):\n"
            "    meta_link = models.OneToOneField(\n"
            "        'meta_effective.MetaParent', on_delete=models.CASCADE, parent_link=True\n"
            "    )\n\n"
            "class ProxyParent(models.Model):\n"
            "    pass\n\n"
            "class ProxyParentView(ProxyParent):\n"
            "    class Meta:\n"
            "        proxy = True\n\n"
            "class ProxyChild(ProxyParentView):\n"
            "    pass\n",
            encoding="utf-8",
        )
        for package in ("fallback", "ambiguous"):
            app_dir = self.root / package
            app_dir.mkdir()
            (app_dir / "models.py").write_text(
                "from django.db import models\n\n"
                "class Parent(models.Model):\n"
                "    pass\n\n"
                "class Child(Parent):\n"
                "    link = models.OneToOneField(\n"
                f"        '{package}.Parent', on_delete=models.CASCADE, parent_link=True\n"
                "    )\n",
                encoding="utf-8",
            )
        (self.root / "ambiguous" / "apps.py").write_text(
            "from django.apps import AppConfig\n\n"
            "class FirstConfig(AppConfig):\n"
            "    name = 'ambiguous'\n"
            "    label = 'first'\n\n"
            "class SecondConfig(AppConfig):\n"
            "    name = 'ambiguous'\n"
            "    label = 'second'\n",
            encoding="utf-8",
        )

        models = {
            (model.app_name, model.name): model
            for app in scan_workspace(str(self.root)).apps
            for model in app.models
        }
        for package, model in (
            ("labelled", "Child"),
            ("labelled", "LocalChild"),
            ("labelled", "MetaChild"),
            ("fallback", "Child"),
            ("ambiguous", "Child"),
        ):
            with self.subTest(package=package, model=model):
                self.assertEqual(models[package, model].implicit_parent_links, set())
        self.assertEqual(models["labelled", "ProxyChild"].implicit_parent_links, {"proxyparent_ptr"})

    def test_conditional_parent_link_is_not_a_blocking_field(self) -> None:
        for app, parent in (("basepage", "BasePage"), ("core", "Page")):
            directory = self.root / app
            directory.mkdir()
            (directory / "models.py").write_text(
                "from django.db import models\n"
                f"class {parent}(models.Model):\n"
                "    pass\n",
                encoding="utf-8",
            )
        blog = self.root / "blog"
        (blog / "models.py").write_text(
            "from django.db import models\n"
            "import swapper\n"
            'if swapper.is_swapped("core", "Page"):\n'
            "    from basepage.models import BasePage as Page\n"
            "else:\n"
            "    from core.models import Page\n"
            "class Post(Page):\n"
            "    title = models.CharField(max_length=100)\n",
            encoding="utf-8",
        )
        (blog / "migrations" / "0001_initial.py").write_text(
            _migration(
                '        migrations.CreateModel(name="Post", fields=[\n'
                '            (parent_rel_name, models.OneToOneField(to=page_model, parent_link=True)),\n'
                '            ("title", models.CharField(max_length=100)),\n'
                "        ]),\n"
            ),
            encoding="utf-8",
        )

        self.assertEqual(detect_drift(self.root).drifted, [])

    def test_explicit_parent_link_leaves_other_concrete_parent_links_implicit(self) -> None:
        accounts = self.root / "accounts"
        accounts.mkdir()
        (accounts / "models.py").write_text(
            "from django.db import models\n\n"
            "class Author(models.Model):\n"
            "    name = models.CharField(max_length=100)\n",
            encoding="utf-8",
        )
        blog = self.root / "blog"
        (blog / "models.py").write_text(
            "from django.db import models\n"
            "from accounts.models import Author as Writer\n\n"
            "class Post(models.Model):\n"
            "    title = models.CharField(max_length=100)\n\n"
            "class Byline(Post, Writer):\n"
            "    post = models.OneToOneField('blog.Post', models.CASCADE, parent_link=True)\n",
            encoding="utf-8",
        )
        (blog / "migrations" / "0002_byline.py").write_text(
            _migration(
                '        migrations.CreateModel(name="Byline", fields=[("post", None)]),\n',
                '[("blog", "0001_initial")]',
            ),
            encoding="utf-8",
        )

        self.assertEqual(detect_drift(self.root).drifted, [])

        (blog / "migrations" / "0002_byline.py").write_text(
            _migration(
                '        migrations.CreateModel(name="Byline", fields=[("author_ptr", None)]),\n',
                '[("blog", "0001_initial")]',
            ),
            encoding="utf-8",
        )
        self.assertEqual(
            detect_drift(self.root).drifted,
            [ModelDrift(app="blog", model="byline", missing_in_migrations=["post"])],
        )

    def test_inherited_explicit_parent_link_uses_its_declaration_file(self) -> None:
        blog = self.root / "blog"
        (blog / "abstract_models.py").write_text(
            "from django.db import models\n\n"
            "class Post(models.Model):\n"
            "    title = models.CharField(max_length=100)\n\n"
            "class ParentLink(models.Model):\n"
            "    parent = models.OneToOneField(Post, models.CASCADE, parent_link=True)\n"
            "    class Meta:\n"
            "        abstract = True\n",
            encoding="utf-8",
        )
        (blog / "models.py").write_text(
            "from django.db import models\n"
            "from .abstract_models import ParentLink, Post as Root\n\n"
            "class PublishedPost(Root, ParentLink):\n"
            "    summary = models.TextField()\n",
            encoding="utf-8",
        )
        (blog / "migrations" / "0002_published.py").write_text(
            _migration(
                '        migrations.CreateModel(name="PublishedPost", fields=[\n'
                '            ("parent", None), ("summary", None),\n'
                '        ]),\n',
                '[("blog", "0001_initial")]',
            ),
            encoding="utf-8",
        )

        self.assertEqual(detect_drift(self.root).drifted, [])

    def test_generic_foreign_key_is_not_a_migrated_column(self) -> None:
        # Django never writes a GenericForeignKey to a migration.
        (self.root / "blog" / "models.py").write_text(
            "from django.contrib.contenttypes.fields import GenericForeignKey\n"
            "from django.db import models\n\n"
            "class Post(models.Model):\n"
            "    title = models.CharField(max_length=100)\n"
            "    object_id = models.PositiveIntegerField()\n"
            '    content_object = GenericForeignKey("content_type", "object_id")\n',
            encoding="utf-8",
        )
        (self.root / "blog" / "migrations" / "0002_object_id.py").write_text(
            _migration(
                '        migrations.AddField(model_name="post", name="object_id", field=None),\n',
                '[("blog", "0001_initial")]',
            ),
            encoding="utf-8",
        )

        self.assertEqual(detect_drift(self.root).drifted, [])

    def test_mptt_generated_tree_fields_do_not_report_drift(self) -> None:
        blog = self.root / "blog"
        (blog / "models.py").write_text(
            "from django.db import models\n"
            "from mptt.models import MPTTModel\n\n"
            "class Post(MPTTModel):\n"
            "    title = models.CharField(max_length=100)\n",
            encoding="utf-8",
        )
        (blog / "migrations" / "0001_initial.py").write_text(
            _migration(
                '        migrations.CreateModel(name="Post", fields=[\n'
                '            ("id", None), ("title", None),\n'
                '            ("lft", models.PositiveIntegerField(editable=False)),\n'
                '            ("rght", models.PositiveIntegerField(editable=False)),\n'
                '            ("tree_id", models.PositiveIntegerField(editable=False, db_index=True)),\n'
                '            ("level", models.PositiveIntegerField(editable=False)),\n'
                "        ]),\n"
            ),
            encoding="utf-8",
        )

        self.assertEqual(detect_drift(self.root).drifted, [])

    def test_directly_imported_array_field_matches_migration(self) -> None:
        blog = self.root / "blog"
        (blog / "models.py").write_text(
            "from django.contrib.postgres.fields import ArrayField\n"
            "from django.db import models\n\n"
            "class Post(models.Model):\n"
            "    title = models.CharField(max_length=100)\n"
            "    tags = ArrayField(models.TextField(), default=list)\n",
            encoding="utf-8",
        )
        (blog / "migrations" / "0002_add_tags.py").write_text(
            "from django.contrib.postgres.fields import ArrayField\n"
            + _migration(
                '        migrations.AddField(model_name="post", name="tags", '
                "field=ArrayField(models.TextField(), default=list)),\n",
                '[("blog", "0001_initial")]',
            ),
            encoding="utf-8",
        )

        report = detect_drift(self.root)
        self.assertEqual(report.drifted, [])

    def test_declared_but_unmigrated_field_blocks(self) -> None:
        report = self._detect({"blog": {"post": {"title", "slug"}}})
        self.assertEqual(len(report.drifted), 1)
        d = report.drifted[0]
        self.assertEqual(d.missing_in_migrations, ["slug"])
        self.assertTrue(d.is_blocking)
        self.assertIn("declared but never migrated", format_drift(report))

    def test_migrated_but_undeclared_field_does_not_block(self) -> None:
        report = self._detect({"blog": {"post": set()}})
        d = report.drifted[0]
        self.assertEqual(d.missing_in_models, ["title"])
        self.assertFalse(d.is_blocking)
        self.assertEqual(report.blocking_count, 0)

    def test_model_with_no_migration_blocks(self) -> None:
        report = self._detect({"blog": {"post": {"title"}, "tag": {"name"}}})
        tag = next(d for d in report.drifted if d.model == "tag")
        self.assertTrue(tag.only_in_models)
        self.assertTrue(tag.is_blocking)

    def test_model_only_in_migrations_does_not_block(self) -> None:
        report = self._detect({"blog": {}})
        d = report.drifted[0]
        self.assertTrue(d.only_in_migrations)
        self.assertFalse(d.is_blocking)

    # --- legend (#57) ----------------------------------------------------
    # Reported by @sevdog: `!!` and `~` were only discoverable by reading the
    # source. Documenting them is worthless if the text and the marks can
    # drift apart later, so these pin the legend to what is actually printed.

    def test_legend_explains_the_mark_it_prints(self) -> None:
        blocking = self._detect({"blog": {"post": {"title", "slug"}}})
        text = format_drift(blocking)
        legend = text.split("\n")[0]
        self.assertTrue(legend.startswith(BLOCKING_MARK), legend)
        self.assertIn("blocking", legend)
        # the mark the legend describes is the mark the entry carries
        entry = next(
            line for line in text.split("\n") if "blog.post" in line
        )
        self.assertTrue(entry.startswith(BLOCKING_MARK), entry)

    def test_advisory_legend_matches_advisory_entry(self) -> None:
        advisory = self._detect({"blog": {"post": set()}})
        text = format_drift(advisory)
        entry = next(line for line in text.split("\n") if "blog.post" in line)
        self.assertTrue(entry.startswith(ADVISORY_MARK), entry)
        self.assertIn(f"{ADVISORY_MARK} advisory", text)

    def test_no_drift_output_carries_no_legend(self) -> None:
        # Nothing is marked, so a legend would be noise on the happy path.
        text = format_drift(self._detect({"blog": {"post": {"id", "title"}}}))
        for line in LEGEND_LINES:
            if line:
                self.assertNotIn(line, text)

    def test_legend_precedes_the_entries(self) -> None:
        text = format_drift(self._detect({"blog": {"post": {"title", "slug"}}}))
        self.assertLess(
            text.index("blocking —"), text.index("blog.post"), text
        )

    def test_implicit_id_is_never_drift(self) -> None:
        # Declared without `id`, migrated with it — Django adds it either way.
        self.assertEqual(self._detect({"blog": {"post": {"title"}}}).drifted, [])

    def test_rename_field_to_implicit_id_is_never_drift(self) -> None:
        # Issue #328: a primary key renamed to `id` (and altered to an
        # auto-created AutoField) must not be reported as "migrated but no
        # longer declared", since `id` is implicit on both sides.
        app = self.root / "cases" / "migrations"
        app.mkdir(parents=True, exist_ok=True)
        (app / "__init__.py").write_text("", encoding="utf-8")
        (app / "0001_initial.py").write_text(
            _migration(
                '        migrations.CreateModel(name="TestCase", fields=[\n'
                '            ("case_id", models.AutoField(primary_key=True, serialize=False)),\n'
                '            ("summary", models.CharField(max_length=255)),\n'
                "        ]),\n"
            ),
            encoding="utf-8",
        )
        (app / "0002_remove_autofield.py").write_text(
            _migration(
                '        migrations.RenameField(model_name="testcase", old_name="case_id", new_name="id"),\n'
                '        migrations.AlterField(\n'
                '            model_name="testcase",\n'
                '            name="id",\n'
                '            field=models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID"),\n'
                "        ),\n"
            ),
            encoding="utf-8",
        )
        report = detect_drift(
            self.root, declared={"blog": {"post": {"id", "title"}}, "cases": {"testcase": {"summary"}}}
        )
        self.assertEqual(report.drifted, [])

    def test_blocking_entries_sort_first(self) -> None:
        report = self._detect({"blog": {"post": set(), "tag": {"name"}}})
        self.assertTrue(report.drifted[0].is_blocking)

    def test_json_shape(self) -> None:
        payload = self._detect({"blog": {"post": {"title", "slug"}}}).to_dict()
        self.assertEqual(payload["summary"]["blocking"], 1)
        self.assertEqual(payload["drifted"][0]["missingInMigrations"], ["slug"])
        self.assertTrue(payload["drifted"][0]["blocking"])


class SameAppNameTwiceTest(unittest.TestCase):
    """Two directories with the same app name must not fight each other.

    django-guardian ships ``example_project/core`` and
    ``example_project_custom_group/core``. The parser labels an app by its
    directory, so the *declared* side merged both; the migration side replayed
    each directory separately. One project's migrations were therefore compared
    against both projects' models, and on the real checkout that produced a
    duplicated row and a **false blocking** finding — the worst outcome for a
    tool people put in a CI gate.
    """

    def _project(self, root: Path, holder: str, model: str, field: str) -> None:
        app = root / holder / "core"
        (app / "migrations").mkdir(parents=True, exist_ok=True)
        (app / "migrations" / "__init__.py").write_text("", encoding="utf-8")
        (app / "migrations" / "0001_initial.py").write_text(
            "from django.db import migrations, models\n"
            "\n"
            "class Migration(migrations.Migration):\n"
            "    operations = [\n"
            "        migrations.CreateModel(\n"
            f"            name='{model}',\n"
            "            fields=[\n"
            "                ('id', models.AutoField(primary_key=True)),\n"
            f"                ('{field}', models.CharField(max_length=10)),\n"
            "            ],\n"
            "        ),\n"
            "    ]\n",
            encoding="utf-8",
        )
        (app / "models.py").write_text(
            "from django.db import models\n"
            "\n"
            f"class {model}(models.Model):\n"
            f"    {field} = models.CharField(max_length=10)\n",
            encoding="utf-8",
        )

    def test_no_duplicate_rows_and_no_false_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._project(root, "example_project", "Alpha", "one")
            self._project(root, "example_project_custom_group", "Beta", "two")

            payload = detect_drift(str(root)).to_dict()

            labels = [(d["app"], d["model"]) for d in payload["drifted"]]
            self.assertEqual(
                len(labels), len(set(labels)), f"duplicate rows: {labels}"
            )
            self.assertEqual(
                payload["summary"]["blocking"],
                0,
                "a model migrated in the sibling project must not read as "
                f"unmigrated: {payload['drifted']}",
            )

    def test_a_real_missing_migration_still_blocks(self) -> None:
        """Merging the two sides must not blunt the check."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._project(root, "example_project", "Alpha", "one")
            app = root / "example_project" / "core"
            app.joinpath("models.py").write_text(
                "from django.db import models\n"
                "\n"
                "class Alpha(models.Model):\n"
                "    one = models.CharField(max_length=10)\n"
                "    never_migrated = models.IntegerField(default=0)\n",
                encoding="utf-8",
            )
            payload = detect_drift(str(root)).to_dict()
            self.assertEqual(payload["summary"]["blocking"], 1)
            self.assertEqual(
                payload["drifted"][0]["missingInMigrations"], ["never_migrated"]
            )


class SameFolderNameDistinctLabelsTest(unittest.TestCase):
    """#308: apps in same-named folders with distinct configured labels.

    Ralph ships five test apps, each in a folder called ``tests``, with
    labels ``tests``, ``custom_fields_tests``, ``mixins_tests`` and so on.
    Grouping the replayed side by folder name merged all five into one
    ``tests`` app, while the declared side keyed models by package — the
    two sides could never agree. Grouping is by the resolved label now,
    on both sides.
    """

    def _write_app(
        self, root: Path, rel: str, label: str | None, model: str
    ) -> Path:
        app = root / rel
        migrations = app / "migrations"
        migrations.mkdir(parents=True)
        (app / "__init__.py").write_text("", encoding="utf-8")
        (migrations / "__init__.py").write_text("", encoding="utf-8")
        if label is not None:
            (app / "apps.py").write_text(
                "from django.apps import AppConfig\n\n"
                "class TestsConfig(AppConfig):\n"
                f"    name = {app.name!r}\n"
                f"    label = {label!r}\n",
                encoding="utf-8",
            )
        (migrations / "0001_initial.py").write_text(
            _migration(
                f'        migrations.CreateModel(name="{model}", fields=[\n'
                '            ("id", None), ("name", None),\n'
                "        ]),\n"
            ),
            encoding="utf-8",
        )
        (app / "models.py").write_text(
            "from django.db import models\n\n"
            f"class {model}(models.Model):\n"
            "    name = models.CharField(max_length=10)\n",
            encoding="utf-8",
        )
        return app

    def _ralph_like_project(self, root: Path) -> None:
        self._write_app(root, "tests", None, "Order")
        self._write_app(root, "lib/mixins/tests", "mixins_tests", "MacModel")
        self._write_app(
            root, "lib/permissions/tests", "permissions_tests", "Article"
        )

    def test_distinct_labels_are_scanned_as_separate_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._ralph_like_project(root)

            report = detect_drift(str(root))

            self.assertEqual(report.apps_scanned, 3)
            self.assertEqual(report.drifted, [])

    def test_real_drift_is_attributed_to_the_configured_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._ralph_like_project(root)
            app = root / "lib" / "mixins" / "tests"
            (app / "models.py").write_text(
                "from django.db import models\n\n"
                "class MacModel(models.Model):\n"
                "    name = models.CharField(max_length=10)\n"
                "    never_migrated = models.IntegerField(default=0)\n",
                encoding="utf-8",
            )

            report = detect_drift(str(root))

            self.assertEqual(len(report.drifted), 1)
            drift = report.drifted[0]
            self.assertEqual(drift.app, "mixins_tests")
            self.assertEqual(drift.model, "macmodel")
            self.assertEqual(drift.missing_in_migrations, ["never_migrated"])
            self.assertTrue(drift.is_blocking)

    def test_copies_of_one_labelled_app_still_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_app(root, "a/tests", "shared_tests", "Alpha")
            self._write_app(root, "b/tests", "shared_tests", "Beta")

            report = detect_drift(str(root))

            self.assertEqual(report.apps_scanned, 1)
            self.assertEqual(report.drifted, [])


class NestedAbstractBaseDriftTest(unittest.TestCase):
    """#309: a field from ``NamedMixin.NonUnique`` is declared, not drift."""

    def test_nested_abstract_base_gives_no_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_project(root)
            for app, models_ in {
                "assets": [
                    ("AssetHolder", "models.CharField(max_length=75, db_index=True)"),
                    ("Manufacturer", "models.CharField(max_length=255, unique=True)"),
                ],
                "places": [("Spot", "models.CharField(max_length=20)")],
            }.items():
                field = "label" if app == "places" else "name"
                extra = (
                    '            ("code", models.CharField(max_length=4)),\n'
                    if app == "places"
                    else ""
                )
                (root / app / "migrations").mkdir()
                (root / app / "migrations" / "__init__.py").write_text("", encoding="utf-8")
                body = "".join(
                    f'        migrations.CreateModel(name="{model}", fields=[\n'
                    '            ("id", models.AutoField(primary_key=True)),\n'
                    f'            ("{field}", {declared}),\n'
                    f"{extra}"
                    "        ]),\n"
                    for model, declared in models_
                )
                (root / app / "migrations" / "0001_initial.py").write_text(
                    _migration(body), encoding="utf-8"
                )

            payload = detect_drift(str(root)).to_dict()
            self.assertEqual(payload["drifted"], [])


class BlockingPolicyTest(unittest.TestCase):
    """The narrow blocking rule is a deliberate contract, so pin it."""

    def test_only_the_dangerous_direction_blocks(self) -> None:
        self.assertTrue(ModelDrift("a", "m", missing_in_migrations=["x"]).is_blocking)
        self.assertTrue(ModelDrift("a", "m", only_in_models=True).is_blocking)
        self.assertFalse(ModelDrift("a", "m", missing_in_models=["x"]).is_blocking)
        self.assertFalse(ModelDrift("a", "m", only_in_migrations=True).is_blocking)


if __name__ == "__main__":
    unittest.main()


class HistoricalModelTest(unittest.TestCase):
    def _undeclared(self, name: str, fields: tuple[str, ...]) -> list[str]:
        columns = "".join(f'("{f}", models.TextField()), ' for f in fields)
        with tempfile.TemporaryDirectory() as td:
            migrations = Path(td) / "shop" / "migrations"
            migrations.mkdir(parents=True)
            (migrations.parent / "models.py").write_text("", encoding="utf-8")
            (migrations / "0001_initial.py").write_text(
                _migration(f'        migrations.CreateModel(name="{name}", fields=[{columns}]),\n'),
                encoding="utf-8",
            )
            report = detect_drift(td)
        return [d.model for d in report.drifted]

    def test_history_models_are_skipped_under_any_name(self) -> None:
        fields = ("code", "history_id", "history_date", "history_type")
        for name in ("HistoricalOrder", "OrderLog"):
            self.assertEqual(self._undeclared(name, fields), [], name)

    def test_a_model_with_only_a_history_date_is_still_reported(self) -> None:
        self.assertEqual(self._undeclared("HistoricalOrder", ("history_date",)), ["historicalorder"])
