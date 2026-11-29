"""Tests for the static signal-graph parser (signal_graph).

The parser walks every ``.py`` file in the workspace via pure ``ast``,
matches ``@receiver(...)`` decorators and ``x = Signal(...)`` module-level
assignments, and returns the sender→signal→handler DAG plus custom
signal definitions and their ``.send()`` call-sites.
"""

from __future__ import annotations

import ast
import gc
import shutil
import unittest
import weakref
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from orm_lens.models import WorkspaceIndex
from orm_lens.signals_parser import signal_graph

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "miniapp"


def _copy_miniapp(dest: Path) -> None:
    for app in ("orders", "users"):
        shutil.copytree(FIXTURE_ROOT / app, dest / app)


def _write(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


class SignalGraphTest(unittest.TestCase):
    def test_receiver_post_save_with_sender_resolves_to_model(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(
                root / "notifications" / "signals.py",
                "from django.db.models.signals import post_save\n"
                "from django.dispatch import receiver\n"
                "from orders.models import Order\n\n"
                "@receiver(post_save, sender=Order)\n"
                "def notify_order_saved(sender, instance, **kwargs):\n"
                "    pass\n",
            )

            result = signal_graph(str(root))

            self.assertEqual(len(result["edges"]), 1)
            edge = result["edges"][0]
            self.assertEqual(edge["signal"], "post_save")
            self.assertEqual(edge["sender"], "orders.Order")
            self.assertTrue(edge["handler"].endswith("notify_order_saved"))
            self.assertIn("notifications", edge["handler"])
            self.assertTrue(edge.get("builtin"))
            self.assertEqual(result["orphan_handlers"], [])

    def test_receiver_no_sender_gets_null_and_note(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(
                root / "audit" / "signals.py",
                "from django.db.models.signals import pre_delete\n"
                "from django.dispatch import receiver\n\n"
                "@receiver(pre_delete)\n"
                "def log_deletion(sender, instance, **kwargs):\n"
                "    pass\n",
            )

            result = signal_graph(str(root))

            self.assertEqual(len(result["edges"]), 1)
            edge = result["edges"][0]
            self.assertEqual(edge["signal"], "pre_delete")
            self.assertIsNone(edge["sender"])
            self.assertEqual(edge["note"], "no sender = fires for all models")

    def test_no_sender_note_only_on_model_signals(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(
                root / "accounts" / "signals.py",
                "from django.contrib.auth.signals import user_logged_in\n"
                "from django.db.models import signals\n"
                "from django.db.models.signals import pre_migrate\n"
                "from django.dispatch import Signal, receiver\n\n"
                "product_viewed = Signal()\n\n"
                "@receiver(user_logged_in)\n"
                "def remember_login(sender, request, user, **kwargs):\n"
                "    pass\n\n"
                "@receiver(pre_migrate)\n"
                "def before_migrate(sender, **kwargs):\n"
                "    pass\n\n"
                "@receiver(product_viewed)\n"
                "def count_view(sender, **kwargs):\n"
                "    pass\n\n"
                "@receiver(signals.post_save)\n"
                "def audit_every_save(sender, instance, **kwargs):\n"
                "    pass\n",
            )

            edges = signal_graph(str(root))["edges"]

            notes = {e["handler"].rsplit(".", 1)[-1]: e.get("note") for e in edges}
            self.assertEqual(
                notes,
                {
                    "remember_login": None,
                    "before_migrate": None,
                    "count_view": None,
                    "audit_every_save": "no sender = fires for all models",
                },
            )
            self.assertTrue(all(e["sender"] is None for e in edges))

    def test_no_sender_note_kept_for_an_aliased_model_signal(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(
                root / "accounts" / "signals.py",
                "from django.db.models.signals import post_save as saved\n"
                "from django.db.models.signals import pre_migrate as migrating\n"
                "from django.dispatch import receiver\n\n"
                "@receiver(saved)\n"
                "def audit_every_save(sender, instance, **kwargs):\n"
                "    pass\n\n"
                "@receiver(migrating)\n"
                "def before_migrate(sender, **kwargs):\n"
                "    pass\n",
            )

            edges = signal_graph(str(root))["edges"]

            notes = {e["handler"].rsplit(".", 1)[-1]: e.get("note") for e in edges}
            self.assertEqual(
                notes,
                {"audit_every_save": "no sender = fires for all models", "before_migrate": None},
            )

    def test_orphan_handler_when_sender_missing_from_workspace(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(
                root / "notifications" / "signals.py",
                "from django.db.models.signals import post_save\n"
                "from django.dispatch import receiver\n\n"
                "@receiver(post_save, sender=Ghost)\n"
                "def unused_handler(sender, instance, **kwargs):\n"
                "    pass\n",
            )

            result = signal_graph(str(root))

            self.assertEqual(len(result["edges"]), 1)
            edge = result["edges"][0]
            self.assertEqual(edge["sender"], "Ghost")
            self.assertEqual(edge["note"], "sender model not found in workspace")
            self.assertEqual(len(result["orphan_handlers"]), 1)
            self.assertIn("unused_handler", result["orphan_handlers"][0]["handler"])

    def test_custom_signal_definition_and_send(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(
                root / "orders" / "signals.py",
                "from django.dispatch import Signal\n\n"
                "order_shipped = Signal()\n",
            )
            _write(
                root / "orders" / "services.py",
                "from orders.signals import order_shipped\n\n"
                "def ship(order):\n"
                "    order_shipped.send(sender=order.__class__, order=order)\n",
            )

            result = signal_graph(str(root))

            self.assertEqual(len(result["custom_signals"]), 1)
            sig = result["custom_signals"][0]
            self.assertEqual(sig["name"], "order_shipped")
            self.assertIn("orders.signals", sig["fqn"])
            self.assertTrue(sig["defined_in"].endswith("signals.py:3"))
            self.assertEqual(len(sig["sent_from"]), 1)
            self.assertTrue(sig["sent_from"][0].endswith("services.py:4"))

    def test_receiver_string_sender_resolves(self) -> None:
        """``sender="Order"`` string reference also resolves via the model index."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(
                root / "notifications" / "signals.py",
                "from django.db.models.signals import post_save\n"
                "from django.dispatch import receiver\n\n"
                "@receiver(post_save, sender='Order')\n"
                "def h(sender, instance, **kwargs):\n"
                "    pass\n",
            )
            result = signal_graph(str(root))
            self.assertEqual(result["edges"][0]["sender"], "orders.Order")

    def test_receiver_settings_auth_user_sender_resolves(self) -> None:
        """End-to-end regression: ``sender=settings.AUTH_USER_MODEL`` must
        resolve to the workspace's User model rather than orphan out.

        The miniapp fixture ships a ``users.User`` model that falls under
        the "model literally named User" branch of :func:`find_user_model`,
        so this exercises the whole ``signal_graph`` pipeline.
        """
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(
                root / "notifications" / "signals.py",
                "from django.conf import settings\n"
                "from django.db.models.signals import post_save\n"
                "from django.dispatch import receiver\n\n"
                "@receiver(post_save, sender=settings.AUTH_USER_MODEL)\n"
                "def on_user_saved(sender, instance, **kwargs):\n"
                "    pass\n",
            )
            result = signal_graph(str(root))

            self.assertEqual(len(result["edges"]), 1)
            edge = result["edges"][0]
            self.assertEqual(edge["sender"], "users.User")
            self.assertNotIn("note", edge)
            self.assertEqual(result["orphan_handlers"], [])


class SignalConnectTest(unittest.TestCase):
    """``signal.connect(handler, sender=Model)`` registers a receiver just
    like ``@receiver`` does (issue #183)."""

    def _edges(self, body: str) -> list[dict]:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_miniapp(root)
            _write(root / "orders" / "apps.py", body)
            return signal_graph(str(root))["edges"]

    def test_connect_with_sender(self) -> None:
        edges = self._edges(
            "from django.db.models.signals import post_delete\n"
            "from orders.handlers import delete_file_from_storage\n"
            "from orders.models import Order\n\n"
            "def ready():\n"
            "    post_delete.connect(delete_file_from_storage, sender=Order)\n"
        )
        self.assertEqual(
            edges,
            [
                {
                    "signal": "post_delete",
                    "sender": "orders.Order",
                    "handler": "delete_file_from_storage",
                    "file": "orders/apps.py:6",
                    "builtin": True,
                }
            ],
        )

    def test_connect_without_sender_fires_for_all_models(self) -> None:
        edges = self._edges(
            "from django.db.models.signals import post_delete\n\n"
            "post_delete.connect(handlers.audit)\n"
        )
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["handler"], "handlers.audit")
        self.assertIsNone(edges[0]["sender"])
        self.assertEqual(edges[0]["note"], "no sender = fires for all models")

    def test_connect_on_dotted_signal(self) -> None:
        edges = self._edges(
            "from django.db import models\n\n"
            "models.signals.post_delete.connect(receiver=cleanup, sender='Order')\n"
        )
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["signal"], "models.signals.post_delete")
        self.assertEqual(edges[0]["handler"], "cleanup")
        self.assertEqual(edges[0]["sender"], "orders.Order")

    def test_connect_with_positional_sender(self) -> None:
        edges = self._edges(
            "from django.db.models.signals import post_save, pre_save\n"
            "from orders.handlers import delete_file_from_storage\n"
            "from orders.models import Order\n\n"
            "def ready():\n"
            "    pre_save.connect(delete_file_from_storage, Order)\n"
            "    post_save.connect(delete_file_from_storage, 'Order')\n"
        )
        self.assertEqual(len(edges), 2)
        self.assertEqual(edges[0]["sender"], "orders.Order")
        self.assertNotIn("note", edges[0])
        self.assertEqual(edges[1]["sender"], "orders.Order")
        self.assertNotIn("note", edges[1])

    def test_unrelated_connect_calls_are_ignored(self) -> None:
        edges = self._edges(
            "import socket\n\n"
            "sock = socket.socket()\n"
            "sock.connect(address)\n"
            "some_socket.connect(host, port)\n"
            "db.connect(dsn)\n"
        )
        self.assertEqual(edges, [])


class SignalGraphParsingTest(unittest.TestCase):
    def test_files_without_signal_tokens_are_not_parsed(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _write(root / "helpers.py", "def total(items):\n    return sum(items)\n")
            _write(root / "events.py", "event = Signal()\n")
            with patch("orm_lens.signals_parser.ast.parse", wraps=ast.parse) as parse:
                result = signal_graph(tmp, WorkspaceIndex())

            filenames = [call.kwargs["filename"] for call in parse.call_args_list]
            self.assertNotIn(str(root / "helpers.py"), filenames)
            self.assertIn(str(root / "events.py"), filenames)
            self.assertEqual(result["custom_signals"][0]["fqn"], "events.event")

    def test_trees_do_not_accumulate_across_signal_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for i in range(12):
                _write(root / f"events_{i}.py", "event = Signal()\nevent.send()\n")
            trees: list[weakref.ReferenceType[ast.Module]] = []
            live_counts: list[int] = []
            parse = ast.parse

            def track_tree(source: str, filename: str) -> ast.Module:
                tree = parse(source, filename=filename)
                trees.append(weakref.ref(tree))
                gc.collect()
                live_counts.append(sum(ref() is not None for ref in trees))
                return tree

            with patch("orm_lens.signals_parser.ast.parse", side_effect=track_tree):
                result = signal_graph(tmp, WorkspaceIndex())

            self.assertEqual(len(result["custom_signals"]), 12)
            self.assertTrue(all(len(s["sent_from"]) == 1 for s in result["custom_signals"]))
            # Allow the preceding tree to live until the next parse returns.
            self.assertLessEqual(max(live_counts), 2)

    def test_uses_before_definitions_still_resolve(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            uses = root / "uses.py"
            definitions = root / "events.py"
            _write(uses, "event.connect(handle)\nevent.send_robust()\n")
            _write(definitions, "event = Signal()\n")
            with patch("orm_lens.parser.iter_workspace_py_files", return_value=[uses, definitions]):
                result = signal_graph(tmp, WorkspaceIndex())

            self.assertEqual(result, {
                "edges": [{"signal": "event", "sender": None, "handler": "handle", "file": "uses.py:1"}],
                "custom_signals": [{
                    "name": "event", "fqn": "events.event", "defined_in": "events.py:1",
                    "sent_from": ["uses.py:2"],
                }],
                "orphan_handlers": [],
            })

    def test_normalized_unicode_identifiers_are_not_filtered_out(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _write(root / "events.py", "event = Ｓｉｇｎａｌ()\n")
            _write(root / "uses.py", "event.ｓｅｎｄ()\nevent.ｓｅｎｄ_robust()\n")
            _write(root / "hooks.py", "event.ｃｏｎｎｅｃｔ(handle)\n")
            _write(root / "handlers.py", "from django.dispatch import ｒｅｃｅｉｖｅｒ as on\n"
                   "@on(event)\ndef handle(**kwargs): pass\n")

            result = signal_graph(tmp, WorkspaceIndex())

            self.assertEqual(result["custom_signals"], [{
                "name": "event", "fqn": "events.event", "defined_in": "events.py:1",
                "sent_from": ["uses.py:1", "uses.py:2"],
            }])
            self.assertCountEqual(result["edges"], [
                {"signal": "event", "sender": None, "handler": "handle", "file": "hooks.py:1"},
                {"signal": "event", "sender": None, "handler": "handlers.handle", "file": "handlers.py:3"},
            ])
            self.assertEqual(result["orphan_handlers"], [])

    def test_invalid_and_unreadable_candidates_are_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sources = {
                "bad_definition.py": "event = Signal(\n",
                "bad_use.py": "event.send(\n",
                "events.py": "event = Signal()\nevent.send()\n",
            }
            for name, source in sources.items():
                _write(root / name, source)
            paths = [root / name for name in [*sources, "removed.py"]]
            with patch("orm_lens.parser.iter_workspace_py_files", return_value=paths):
                result = signal_graph(tmp, WorkspaceIndex())

            self.assertEqual(result, {
                "edges": [],
                "custom_signals": [{
                    "name": "event", "fqn": "events.event", "defined_in": "events.py:1",
                    "sent_from": ["events.py:2"],
                }],
                "orphan_handlers": [],
            })


class SrcLayoutModuleNamesTest(unittest.TestCase):
    def test_src_layout_strips_non_package_prefix(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "src" / "shop" / "__init__.py", "")
            _write(
                root / "src" / "shop" / "signals.py",
                "from django.dispatch import Signal\n\n"
                "order_paid = Signal()\n",
            )
            _write(
                root / "src" / "shop" / "receivers.py",
                "from django.dispatch import receiver\n"
                "from shop.signals import order_paid\n\n"
                "@receiver(order_paid)\n"
                "def send_receipt(sender, **kwargs):\n"
                "    pass\n",
            )

            result = signal_graph(str(root))

            self.assertEqual(len(result["edges"]), 1)
            edge = result["edges"][0]
            self.assertEqual(edge["signal"], "order_paid")
            self.assertEqual(edge["handler"], "shop.receivers.send_receipt")
            self.assertTrue(edge["file"].startswith("src/shop/receivers.py:"))
            custom = result["custom_signals"][0]
            self.assertEqual(custom["fqn"], "shop.signals.order_paid")
            self.assertTrue(custom["defined_in"].startswith("src/shop/signals.py:"))

    def test_flat_layout_keeps_names(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "shop" / "__init__.py", "")
            _write(
                root / "shop" / "signals.py",
                "from django.dispatch import Signal\n\n"
                "order_paid = Signal()\n",
            )
            _write(
                root / "shop" / "receivers.py",
                "from django.dispatch import receiver\n"
                "from shop.signals import order_paid\n\n"
                "@receiver(order_paid)\n"
                "def send_receipt(sender, **kwargs):\n"
                "    pass\n",
            )

            result = signal_graph(str(root))

            self.assertEqual(len(result["edges"]), 1)
            edge = result["edges"][0]
            self.assertEqual(edge["signal"], "order_paid")
            self.assertEqual(edge["handler"], "shop.receivers.send_receipt")
            custom = result["custom_signals"][0]
            self.assertEqual(custom["fqn"], "shop.signals.order_paid")
            self.assertEqual(custom["defined_in"], "shop/signals.py:3")


if __name__ == "__main__":
    unittest.main()
