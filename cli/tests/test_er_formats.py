"""Tests for the DBML / D2 / PlantUML / Graphviz DOT ER-diagram emitters.

The community-standard export formats must draw the *same graph* the
Mermaid builder draws: identical relation resolution (including
``settings.AUTH_USER_MODEL``), identical in-workspace filtering, and a
faithful primary-key story (explicit ``primary_key=True`` wins, implicit
Django ``id`` is synthesized otherwise). Absolute machine paths must never
leak into shareable diagram text.
"""

from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from orm_lens.cli import _build_mermaid, main
from orm_lens.er_formats import build_d2, build_dbml, build_dot, build_plantuml
from orm_lens.parser import DEFAULT_EXCLUDES, scan_workspace

FIXTURES = Path(__file__).parent / "fixtures"
MINIAPP = FIXTURES / "miniapp"


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        exit_code = main(argv)
    return exit_code, out.getvalue(), err.getvalue()


class MiniappAllFormatsTest(unittest.TestCase):
    """Integration over the real miniapp fixture (orders + users apps)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.index = scan_workspace(str(MINIAPP), DEFAULT_EXCLUDES)

    def test_dbml_tables_refs_and_on_delete(self) -> None:
        dbml = build_dbml(self.index)
        self.assertIn("Table orders.Order {", dbml)
        self.assertIn("Table users.User {", dbml)
        # Implicit Django pk synthesized so refs point at a declared column.
        self.assertIn("id AutoField [pk]", dbml)
        # FK ref carries the on_delete policy as a DBML ref setting.
        self.assertIn("Ref: orders.Order.user > users.User.id [delete: cascade]", dbml)

    def test_dbml_never_leaks_absolute_paths(self) -> None:
        dbml = build_dbml(self.index)
        self.assertNotIn("C:/", dbml)
        self.assertNotIn("C:\\", dbml)
        self.assertIn("orders/models.py", dbml)

    def test_dbml_notes_use_one_based_source_lines(self) -> None:
        dbml = build_dbml(self.index)
        self.assertIn("Note: 'line 4 of orders/models.py'", dbml)
        self.assertIn("Note: 'line 13 of orders/models.py'", dbml)

    def test_d2_sql_tables_and_edges(self) -> None:
        d2 = build_d2(self.index)
        self.assertIn("orders.Order: {", d2)
        self.assertIn("shape: sql_table", d2)
        self.assertIn("id: AutoField {constraint: primary_key}", d2)
        self.assertIn('orders.Order.user -> users.User.id: "ForeignKey · CASCADE"', d2)

    def test_plantuml_entities_and_crows_feet(self) -> None:
        puml = build_plantuml(self.index)
        self.assertTrue(puml.startswith("@startuml"))
        self.assertTrue(puml.rstrip().endswith("@enduml"))
        self.assertIn('entity "orders.Order" as orders_Order {', puml)
        self.assertIn("orders_Order }o--|| users_User : user / CASCADE", puml)

    def test_dot_clusters_tables_and_edges(self) -> None:
        dot = build_dot(self.index)
        self.assertTrue(dot.startswith("digraph orm_lens {"))
        self.assertIn('subgraph "cluster_orders" {', dot)
        self.assertIn('"orders.Order" [label=<<TABLE', dot)
        self.assertIn(
            '"orders.Order" -> "users.User" '
            '[label="user → id / ForeignKey / CASCADE", dir="both", '
            'arrowtail="crow", arrowhead="tee"];',
            dot,
        )

    def test_dot_never_leaks_absolute_paths(self) -> None:
        dot = build_dot(self.index)
        self.assertNotIn("C:/", dot)
        self.assertNotIn("C:\\", dot)
        self.assertNotIn(str(MINIAPP.resolve()), dot)

    def test_same_edge_set_as_mermaid(self) -> None:
        """Every format must draw the same number of relations."""
        _, mermaid_out, _ = _run(["er", "--path", str(MINIAPP)])
        mermaid_edges = [
            line
            for line in mermaid_out.splitlines()
            if "--" in line and ":" in line
        ]
        dbml_refs = [
            line
            for line in build_dbml(self.index).splitlines()
            if line.startswith("Ref: ")
        ]
        dot_edges = [
            line
            for line in build_dot(self.index).splitlines()
            if " -> " in line
        ]
        self.assertEqual(len(mermaid_edges), len(dbml_refs))
        self.assertEqual(len(mermaid_edges), len(dot_edges))
        self.assertGreater(len(dbml_refs), 0)


class SyntheticSchemaTest(unittest.TestCase):
    """Explicit pk, self-FK, M2M-through, and AUTH_USER_MODEL resolution."""

    def _index_for(self, models_py: str):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = Path(tmp.name) / "blog"
        app.mkdir()
        (app / "__init__.py").write_text("", encoding="utf-8")
        (app / "models.py").write_text(models_py, encoding="utf-8")
        return scan_workspace(tmp.name, DEFAULT_EXCLUDES)

    def test_explicit_primary_key_respected(self) -> None:
        idx = self._index_for(
            "from django.db import models\n"
            "class Token(models.Model):\n"
            "    jti = models.CharField(max_length=64, primary_key=True)\n"
            "    note = models.TextField()\n"
        )
        dbml = build_dbml(idx)
        self.assertIn("jti CharField [pk]", dbml)
        self.assertNotIn("id AutoField [pk]", dbml)
        puml = build_plantuml(idx)
        self.assertIn("* jti : CharField", puml)
        dot = build_dot(idx)
        self.assertIn("<B>jti</B></TD><TD>CharField · PK", dot)
        self.assertNotIn("<B>id</B></TD><TD>AutoField · PK", dot)

    def test_self_fk_and_m2m_through(self) -> None:
        idx = self._index_for(
            "from django.db import models\n"
            "class Category(models.Model):\n"
            "    parent = models.ForeignKey(\n"
            "        'self', on_delete=models.SET_NULL, null=True)\n"
            "class Post(models.Model):\n"
            "    tags = models.ManyToManyField(\n"
            "        'Category', through='Tagging')\n"
            "class Tagging(models.Model):\n"
            "    post = models.ForeignKey(Post, on_delete=models.CASCADE)\n"
            "    category = models.ForeignKey(\n"
            "        Category, on_delete=models.CASCADE)\n"
        )
        dbml = build_dbml(idx)
        self.assertIn(
            "Ref: blog.Category.parent > blog.Category.id [delete: set null]",
            dbml,
        )
        self.assertIn("Ref: blog.Post.tags <> blog.Category.id", dbml)
        d2 = build_d2(idx)
        self.assertIn("through Tagging", d2)

    def test_dbml_maps_django_61_db_level_on_delete(self) -> None:
        idx = self._index_for(
            "from django.db import models\n"
            "class Post(models.Model):\n"
            "    pass\n"
            "class Comment(models.Model):\n"
            "    post = models.ForeignKey(Post, on_delete=models.DB_CASCADE)\n"
            "    reply_to = models.ForeignKey(\n"
            "        'self', null=True, on_delete=models.DB_SET_NULL)\n"
            "    pinned_on = models.ForeignKey(\n"
            "        Post, default=1, on_delete=models.DB_SET_DEFAULT,\n"
            "        related_name='pins')\n"
        )
        dbml = build_dbml(idx)
        self.assertIn(
            "Ref: blog.Comment.post > blog.Post.id [delete: cascade]", dbml
        )
        self.assertIn(
            "Ref: blog.Comment.reply_to > blog.Comment.id [delete: set null]",
            dbml,
        )
        self.assertIn(
            "Ref: blog.Comment.pinned_on > blog.Post.id [delete: set default]",
            dbml,
        )

    def test_auth_user_model_resolves_like_mermaid(self) -> None:
        idx = self._index_for(
            "from django.conf import settings\n"
            "from django.db import models\n"
            "from django.contrib.auth.models import AbstractUser\n"
            "class Member(AbstractUser):\n"
            "    pass\n"
            "class Note(models.Model):\n"
            "    author = models.ForeignKey(\n"
            "        settings.AUTH_USER_MODEL, on_delete=models.CASCADE)\n"
        )
        dbml = build_dbml(idx)
        self.assertIn("Ref: blog.Note.author > blog.Member.id", dbml)

    def test_out_of_workspace_targets_skipped(self) -> None:
        idx = self._index_for(
            "from django.db import models\n"
            "class Vote(models.Model):\n"
            "    poll = models.ForeignKey(\n"
            "        'polls.Poll', on_delete=models.CASCADE)\n"
        )
        for text in (build_dbml(idx), build_d2(idx), build_plantuml(idx), build_dot(idx)):
            self.assertNotIn("polls.Poll", text)

    def test_taggable_manager_external_target_skipped(self) -> None:
        idx = self._index_for(
            "from django.db import models\n"
            "from taggit.managers import TaggableManager\n"
            "class Post(models.Model):\n"
            "    tags = TaggableManager()\n"
        )
        outputs = (
            _build_mermaid(idx),
            build_dbml(idx),
            build_d2(idx),
            build_plantuml(idx),
            build_dot(idx),
        )
        for text in outputs:
            self.assertNotIn("taggit.Tag", text)

    def test_fk_ref_targets_explicit_pk_column(self) -> None:
        """A ref must point at the column that exists on the target table —
        the declared PK, not a hardcoded ``id``. Also covers spaced
        ``primary_key = True`` (hand-written, non-black style)."""
        idx = self._index_for(
            "from django.db import models\n"
            "class Product(models.Model):\n"
            "    sku = models.CharField(max_length=64, primary_key = True)\n"
            "class Order(models.Model):\n"
            "    product = models.ForeignKey(\n"
            "        Product, on_delete=models.PROTECT)\n"
        )
        dbml = build_dbml(idx)
        # Spaced kwarg still detected → no fabricated id row in Product.
        self.assertIn("Table blog.Product {\n  sku CharField [pk]", dbml)
        self.assertIn(
            "Ref: blog.Order.product > blog.Product.sku [delete: restrict]",
            dbml,
        )
        d2 = build_d2(idx)
        self.assertIn("blog.Order.product -> blog.Product.sku", d2)
        self.assertNotIn("blog.Product.id", d2)
        dot = build_dot(idx)
        self.assertIn("product → sku / ForeignKey / PROTECT", dot)

    def test_d2_quotes_reserved_keywords(self) -> None:
        """D2 reads ``width: IntegerField`` as the table's width, not as a
        column; reserved names must be quoted to stay rows and edge ends."""
        idx = self._index_for(
            "from django.db import models\n"
            "class Label(models.Model):\n"
            "    label = models.CharField(max_length=64, primary_key=True)\n"
            "class Image(models.Model):\n"
            "    width = models.IntegerField()\n"
            "    height = models.IntegerField()\n"
            "    title = models.CharField(max_length=64)\n"
            "    link = models.ForeignKey(Label, on_delete=models.CASCADE)\n"
        )
        d2 = build_d2(idx)
        self.assertIn('blog."Label": {\n  shape: sql_table\n', d2)
        self.assertIn('  "label": CharField {constraint: primary_key}', d2)
        self.assertIn('  "width": IntegerField\n  "height": IntegerField\n', d2)
        self.assertIn("  title: CharField\n", d2)
        self.assertIn('  "link": ForeignKey {constraint: foreign_key}', d2)
        self.assertIn('blog.Image."link" -> blog."Label"."label"', d2)


class MermaidSameNameModelsTest(unittest.TestCase):
    """Two apps defining the same class name stay two Mermaid entities (#223)."""

    def _index_for(self, apps: dict[str, str]):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for label, models_py in apps.items():
            app = Path(tmp.name) / label
            app.mkdir()
            (app / "__init__.py").write_text("", encoding="utf-8")
            (app / "models.py").write_text(models_py, encoding="utf-8")
        return scan_workspace(tmp.name, DEFAULT_EXCLUDES)

    def test_colliding_names_get_their_app_prefix(self) -> None:
        idx = self._index_for(
            {
                "basket": (
                    "from django.db import models\n"
                    "class Basket(models.Model):\n"
                    "    owner = models.CharField(max_length=50)\n"
                    "class Line(models.Model):\n"
                    "    basket = models.ForeignKey(Basket, on_delete=models.CASCADE)\n"
                    "    quantity = models.IntegerField()\n"
                ),
                "order": (
                    "from django.db import models\n"
                    "class Order(models.Model):\n"
                    "    number = models.CharField(max_length=20)\n"
                    "class Line(models.Model):\n"
                    "    order = models.ForeignKey(Order, on_delete=models.CASCADE)\n"
                    "    title = models.CharField(max_length=100)\n"
                ),
            }
        )
        mermaid = _build_mermaid(idx).splitlines()
        self.assertIn("  basket_Line {", mermaid)
        self.assertIn("  order_Line {", mermaid)
        self.assertNotIn("  Line {", mermaid)
        # Names that are unique stay bare.
        self.assertIn("  Basket {", mermaid)
        self.assertIn("  Order {", mermaid)
        self.assertIn('  basket_Line }o--|| Basket : "basket [CASCADE]"', mermaid)
        self.assertIn('  order_Line }o--|| Order : "order [CASCADE]"', mermaid)
        # Each entity keeps only its own columns.
        body = "\n".join(mermaid)
        self.assertIn("basket_Line {\n    IntegerField quantity\n  }", body)
        self.assertIn("order_Line {\n    CharField title\n  }", body)

    def test_edges_to_a_colliding_name_pick_the_right_app(self) -> None:
        idx = self._index_for(
            {
                "basket": (
                    "from django.db import models\n"
                    "class Line(models.Model):\n"
                    "    quantity = models.IntegerField()\n"
                    "class LineAttribute(models.Model):\n"
                    "    line = models.ForeignKey(Line, on_delete=models.CASCADE)\n"
                ),
                "order": (
                    "from django.db import models\n"
                    "class Line(models.Model):\n"
                    "    title = models.CharField(max_length=100)\n"
                    "    parent = models.ForeignKey('self', on_delete=models.CASCADE)\n"
                ),
                "refund": (
                    "from django.db import models\n"
                    "class Refund(models.Model):\n"
                    "    line = models.ForeignKey('order.Line', on_delete=models.PROTECT)\n"
                ),
            }
        )
        mermaid = _build_mermaid(idx).splitlines()
        # Same app as the field wins for a bare name.
        self.assertIn(
            '  LineAttribute }o--|| basket_Line : "line [CASCADE]"', mermaid
        )
        # 'self' points at the model's own entity.
        self.assertIn(
            '  order_Line }o--|| order_Line : "parent [CASCADE]"', mermaid
        )
        # An app-qualified reference keeps its app.
        self.assertIn('  Refund }o--|| order_Line : "line [PROTECT]"', mermaid)

    def test_unique_names_are_unchanged(self) -> None:
        """Projects without duplicate class names get bare entity names."""
        index = scan_workspace(str(FIXTURES / "golden" / "saleor"), DEFAULT_EXCLUDES)
        names = [m.name for app in index.apps for m in app.models]
        self.assertEqual(len(names), len(set(names)))
        entities = [
            line[2:-2]
            for line in _build_mermaid(index).splitlines()
            if line.startswith("  ") and line.endswith(" {")
        ]
        self.assertEqual(entities, names)


class SameNameModelEdgesAllFormatsTest(unittest.TestCase):
    """DBML, D2, PlantUML and DOT point a relation at the right one of two
    same-named models, as Mermaid does since #223."""

    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        apps = {
            "basket": (
                "from django.db import models\n"
                "class Line(models.Model):\n"
                "    quantity = models.IntegerField()\n"
                "class LineAttribute(models.Model):\n"
                "    line = models.ForeignKey(Line, on_delete=models.CASCADE)\n"
            ),
            "order": (
                "from django.db import models\n"
                "class Line(models.Model):\n"
                "    title = models.CharField(max_length=100)\n"
                "    parent = models.ForeignKey('self', on_delete=models.CASCADE)\n"
                "class Refund(models.Model):\n"
                "    line = models.ForeignKey(Line, on_delete=models.CASCADE)\n"
            ),
            "checkout": (
                "from django.db import models\n"
                "class Receipt(models.Model):\n"
                "    line = models.ForeignKey('order.Line', on_delete=models.PROTECT)\n"
            ),
        }
        for label, models_py in apps.items():
            app = Path(tmp.name) / label
            app.mkdir()
            (app / "__init__.py").write_text("", encoding="utf-8")
            (app / "models.py").write_text(models_py, encoding="utf-8")
        self.index = scan_workspace(tmp.name, DEFAULT_EXCLUDES)

    def test_dbml(self) -> None:
        dbml = build_dbml(self.index)
        self.assertIn("Ref: basket.LineAttribute.line > basket.Line.id", dbml)
        self.assertIn("Ref: order.Line.parent > order.Line.id", dbml)
        self.assertIn("Ref: order.Refund.line > order.Line.id", dbml)
        self.assertIn("Ref: checkout.Receipt.line > order.Line.id", dbml)

    def test_d2(self) -> None:
        d2 = build_d2(self.index)
        self.assertIn("basket.LineAttribute.line -> basket.Line.id", d2)
        self.assertIn("order.Line.parent -> order.Line.id", d2)
        self.assertIn("order.Refund.line -> order.Line.id", d2)
        self.assertIn("checkout.Receipt.line -> order.Line.id", d2)

    def test_plantuml(self) -> None:
        puml = build_plantuml(self.index)
        self.assertIn("basket_LineAttribute }o--|| basket_Line : line", puml)
        self.assertIn("order_Line }o--|| order_Line : parent", puml)
        self.assertIn("order_Refund }o--|| order_Line : line", puml)
        self.assertIn("checkout_Receipt }o--|| order_Line : line", puml)

    def test_dot(self) -> None:
        dot = build_dot(self.index)
        self.assertIn('"basket.LineAttribute" -> "basket.Line"', dot)
        self.assertIn('"order.Line" -> "order.Line"', dot)
        self.assertIn('"order.Refund" -> "order.Line"', dot)
        self.assertIn('"checkout.Receipt" -> "order.Line"', dot)


class CliWiringTest(unittest.TestCase):
    def test_er_format_flags(self) -> None:
        for fmt, marker in (
            ("mermaid", "erDiagram"),
            ("dbml", "Table orders.Order {"),
            ("d2", "shape: sql_table"),
            ("plantuml", "@startuml"),
            ("dot", "digraph orm_lens"),
        ):
            code, out, _ = _run(["er", "--path", str(MINIAPP), "--format", fmt])
            self.assertEqual(code, 0, f"{fmt} exited {code}")
            self.assertIn(marker, out, f"{fmt} output missing {marker!r}")

    def test_er_output_file(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "schema.dbml"
            code, _, err = _run(
                ["er", "--path", str(MINIAPP), "--format", "dbml", "-o", str(target)]
            )
            self.assertEqual(code, 0)
            self.assertIn("Wrote", err)
            self.assertIn("Table orders.Order {", target.read_text(encoding="utf-8"))


class DottedAppNameTest(unittest.TestCase):
    """An app named after its directory may hold a dot (``laravel.io``)."""

    def test_dbml_quotes_an_app_name_that_is_not_an_identifier(self) -> None:
        with TemporaryDirectory() as td:
            app = Path(td) / "api.v2"
            (app / "prisma").mkdir(parents=True)
            (app / "package.json").write_text('{"dependencies": {"@prisma/client": "5"}}', encoding="utf-8")
            (app / "prisma" / "schema.prisma").write_text(
                "model User {\n  id Int @id\n  posts Post[]\n}\n"
                "model Post {\n  id Int @id\n  userId Int\n"
                "  user User @relation(fields: [userId], references: [id], onDelete: Cascade)\n}\n",
                encoding="utf-8",
            )
            dbml = build_dbml(scan_workspace(td, DEFAULT_EXCLUDES, include_other_orms=True))
        self.assertIn('Table "api.v2".User {', dbml)
        self.assertIn('Ref: "api.v2".Post.userId > "api.v2".User.id [delete: cascade]', dbml)
        self.assertNotIn("Table api.v2.", dbml)

    def test_dbml_keeps_a_dotted_model_name_in_its_own_schema(self) -> None:
        with TemporaryDirectory() as td:
            app = Path(td) / "svc"
            (app / "models").mkdir(parents=True)
            (app / "package.json").write_text('{"dependencies": {"sequelize": "6"}}', encoding="utf-8")
            (app / "models" / "audit.js").write_text(
                "const { DataTypes } = require('sequelize');\n"
                "module.exports = (sequelize) => {\n"
                "  const User = sequelize.define('User', { name: DataTypes.STRING });\n"
                "  const Log = sequelize.define('Audit.Log', { msg: DataTypes.STRING });\n"
                "  Log.belongsTo(User);\n"
                "  return Log;\n"
                "};\n",
                encoding="utf-8",
            )
            dbml = build_dbml(scan_workspace(td, DEFAULT_EXCLUDES, include_other_orms=True))
        self.assertIn('Table sequelize."Audit.Log" {', dbml)
        self.assertIn('Ref: sequelize."Audit.Log".UserId > sequelize.User.id', dbml)


if __name__ == "__main__":
    unittest.main()
