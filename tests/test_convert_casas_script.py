"""CASAS annotated text to activity log CSV conversion script."""

from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from har.consistency import import_activity_log
from scripts.convert_casas_to_activity_log import main

CASAS = ("2009-06-10\t07:00:00.5\tM006\tON\tBreakfast begin\n"
         "2009-06-10\t07:10:00\tT003\t19\n"
         "2009-06-10\t07:20:00.9\tM012\tOFF\tBreakfast end\n"
         "2009-06-10 23:50:00 M001 ON Sleeping begin\n"
         "2009-06-11 06:30:00 M001 OFF Sleeping end\n")


class ConvertCasasScriptTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "home.txt"
        self.source.write_text(CASAS, encoding="utf-8")

    def run_main(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main([str(self.source), *args])
        return code, output.getvalue(), errors.getvalue()

    def test_writes_dated_intervals_that_the_importer_reads_like_the_source(self):
        code, output, _ = self.run_main()
        target = self.root / "home_activities.csv"
        self.assertEqual(code, 0)
        self.assertIn("2 activities over 2 days", output)
        self.assertEqual(target.read_text(encoding="utf-8").splitlines(), [
            "activity,start,end",
            "breakfast,2009-06-10 07:00:00,2009-06-10 07:20:00",
            "sleeping,2009-06-10 23:50:00,2009-06-11 06:30:00"])
        self.assertEqual(import_activity_log(target), import_activity_log(self.source))
        code, _, _ = self.run_main("--keep-names", "--force")
        self.assertEqual(code, 0)
        self.assertEqual(target.read_text(encoding="utf-8").splitlines()[1:],
                         ["Breakfast,2009-06-10 07:00:00,2009-06-10 07:20:00",
                          "Sleeping,2009-06-10 23:50:00,2009-06-11 06:30:00"])

    def test_existing_output_needs_force_and_bad_input_keeps_previous_file(self):
        target = self.root / "out.csv"
        target.write_text("previous", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_main("-o", str(target))
        self.assertEqual(target.read_text(encoding="utf-8"), "previous")
        self.source.write_text("2009-06-10 07:00:00 M006 ON\n", encoding="utf-8")
        code, _, errors = self.run_main("-o", str(target), "--force")
        self.assertEqual(code, 1)
        self.assertIn("No complete activity", errors)
        self.assertEqual(target.read_text(encoding="utf-8"), "previous")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["home.txt", "out.csv"])


if __name__ == "__main__":
    unittest.main()
