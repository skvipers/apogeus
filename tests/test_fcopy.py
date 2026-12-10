"""/fcopy: копирование с шары в разрешённые папки — только после кнопки, перезапись — отдельным «да»."""
import unittest
from pathlib import Path

from tests.test_folders import Base, snapshot

_HAS_FOLDERS = (Path(__file__).resolve().parents[1] / "modules" / "installed" / "folders" / "module.py").is_file()


def setUpModule():
    if not _HAS_FOLDERS:
        raise unittest.SkipTest("private module folders is not present")


class FcopyTests(Base):
    def setUp(self):
        super().setUp()
        (self.share / "Docs").mkdir()
        (self.share / "Docs" / "plan.md").write_text("план", encoding="utf-8")
        (self.share / "Docs" / "notes.txt").write_text("заметки", encoding="utf-8")
        (self.share / "Docs" / "api.key").write_text("KEY", encoding="utf-8")
        self.nb = self.home / "data" / "nanobrain"

    def ask(self, a, cmd):
        r = a.assistant.handle_full(cmd)
        self.assertTrue(r.buttons, r.text)
        (yes, data), (no, _) = r.buttons[0]
        self.assertEqual(no, "Отмена")
        return r, yes, data.rsplit(":", 1)[1]

    def service(self):
        p = self.home / "data" / "logs" / "service.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def test_file_to_nanobrain_after_button(self):
        a = self.app()
        self.connect(a)
        before = snapshot(self.share)
        r, yes, pid = self.ask(a, "/fcopy work:Docs/plan.md -> nanobrain/inbox")
        self.assertEqual(yes, "Копировать")
        self.assertIn("work:Docs/plan.md → nanobrain/inbox", r.text)
        self.assertFalse((self.nb / "inbox" / "plan.md").exists())  # Nothing written before button confirmation
        res = a.assistant.handle(f"/yes {pid}")
        self.assertIn("Скопировал 1 файл", res)
        self.assertIn("nanobrain/inbox", res)
        self.assertEqual((self.nb / "inbox" / "plan.md").read_text(encoding="utf-8"), "план")
        self.assertIn("folders copy: work:Docs/plan.md", self.service())
        self.assertEqual(before, snapshot(self.share))

    def test_folder_to_work_copy_skips_secrets(self):
        a = self.app()
        self.connect(a)
        r, _yes, pid = self.ask(a, "/fcopy work:Docs -> job")
        self.assertIn("2 файла", r.text)
        self.assertIn("Скопировал 2 файла", a.assistant.handle(f"/yes {pid}"))
        dest = Path(str(self.home) + "-work") / "job" / "Docs"
        self.assertTrue((dest / "plan.md").is_file())
        self.assertFalse((dest / "api.key").exists())

    def test_overwrite_needs_its_own_yes(self):
        a = self.app()
        self.connect(a)
        target = self.nb / "plan.md"
        target.parent.mkdir(parents=True)
        target.write_text("старое", encoding="utf-8")
        r, yes, pid = self.ask(a, "/fcopy work:Docs/plan.md -> nanobrain")
        self.assertEqual(yes, "Перезаписать")
        self.assertIn("Уже есть: plan.md", r.text)
        self.assertEqual(target.read_text(encoding="utf-8"), "старое")
        res = a.assistant.handle(f"/yes {pid}")
        self.assertIn("Перезаписано: 1", res)
        self.assertEqual(target.read_text(encoding="utf-8"), "план")

    def test_keep_leaves_existing(self):
        a = self.app()
        self.connect(a)
        target = self.nb / "Docs" / "plan.md"
        target.parent.mkdir(parents=True)
        target.write_text("старое", encoding="utf-8")
        r, yes, pid = self.ask(a, "/fcopy work:Docs -> nanobrain --keep")
        self.assertEqual(yes, "Копировать")
        res = a.assistant.handle(f"/yes {pid}")
        self.assertIn("не тронул: 1", res)
        self.assertEqual(target.read_text(encoding="utf-8"), "старое")
        self.assertTrue((self.nb / "Docs" / "notes.txt").is_file())

    def test_file_appeared_after_question_is_not_overwritten(self):
        a = self.app()
        self.connect(a)
        _r, _yes, pid = self.ask(a, "/fcopy work:Docs/plan.md -> nanobrain")
        self.nb.mkdir(parents=True)
        (self.nb / "plan.md").write_text("своё", encoding="utf-8")
        self.assertIn("не тронул: 1", a.assistant.handle(f"/yes {pid}"))
        self.assertEqual((self.nb / "plan.md").read_text(encoding="utf-8"), "своё")

    def test_cancel_and_forbidden_targets(self):
        a = self.app()
        self.connect(a)
        _r, _yes, pid = self.ask(a, "/fcopy work:Docs/plan.md -> nanobrain")
        a.assistant.handle(f"/no {pid}")
        self.assertFalse(self.nb.exists())
        for bad, why in (("work:Docs/plan.md -> ../x", "без .."), ("work:Docs/plan.md -> C:/Windows", "без .."),
                         ("work:Docs/plan.md -> ???", "имя рабочей копии"),
                         ("work:Docs/api.key -> nanobrain", "секрет"), ("work:../outside.txt -> nanobrain", "внутри"),
                         ("work:Docs/plan.md", "Пример"), ("work:Nope -> nanobrain", "нет такого")):
            self.assertIn(why, a.assistant.handle(f"/fcopy {bad}"), bad)
        self.assertFalse(a.registry.permissions.list_pending())
        self.assertNotIn("folders copy: ", self.service())

    def test_tool_does_not_copy(self):
        a = self.app()
        self.connect(a)
        out = a.registry.tools["copy"].fn("work:Docs/plan.md -> nanobrain")
        self.assertIn("@offer /fcopy work:Docs/plan.md -> nanobrain", out)
        self.assertFalse(self.nb.exists())
        self.assertFalse(a.registry.permissions.list_pending())

    def test_fcopy_blocks_junction_source_and_destination(self):
        import os
        import subprocess
        from importlib import util

        outside_dir = self.outside.parent / "fcopy_outside"
        outside_dir.mkdir()
        (outside_dir / "outside_note.txt").write_text("снаружи", encoding="utf-8")

        # 1. Source junction inside share
        src_junc = self.share / "DocsLink"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(src_junc), str(outside_dir)], check=True, capture_output=True)
        else:
            os.symlink(outside_dir, src_junc, target_is_directory=True)

        a = self.app()
        self.connect(a)
        res = a.assistant.handle("/fcopy work:DocsLink/outside_note.txt -> nanobrain")
        self.assertTrue("запрещены" in res or "внутри папки" in res, res)
        self.assertFalse(a.registry.permissions.list_pending())

        # 2. Destination junction inside nanobrain pointing outside
        self.nb.mkdir(parents=True, exist_ok=True)
        dst_junc = self.nb / "escaped"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(dst_junc), str(outside_dir)], check=True, capture_output=True)
        else:
            os.symlink(outside_dir, dst_junc, target_is_directory=True)
        res2 = a.assistant.handle("/fcopy work:Docs/plan.md -> nanobrain/escaped/nested")
        self.assertIn("выходит за разрешённую", res2)
        self.assertFalse((outside_dir / "nested").exists())
        self.assertFalse(a.registry.permissions.list_pending())

        # 3. Direct fcopy_run check: junction inserted before mkdir does not create directory outside root
        spec = util.spec_from_file_location("fm_fc", Path(__file__).parent.parent / "modules" / "installed" / "folders" / "module.py")
        fm = util.module_from_spec(spec)
        spec.loader.exec_module(fm)
        plan = {"src": self.share / "Docs", "src_root": self.share, "files": [("plan.md", 8)]}
        with self.assertRaises(fm.FolderError):
            fm.fcopy_run(plan, self.nb, dst_junc / "newsub", overwrite=True, deadline=10**9)
        self.assertFalse((outside_dir / "newsub").exists())
        self.assertFalse((outside_dir / "plan.md").exists())


if __name__ == "__main__":
    unittest.main()
