import os
import stat
import tempfile
import unittest

from web.src.utilities.filesystem_utilties import write_atomically


class TestWriteAtomically(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "table.txt")

    def write(self, text):
        def write(tmp):
            self.assertNotEqual(tmp, self.path)   # never written in place
            with open(tmp, "w") as fh:
                fh.write(text)
        return write

    def test_replaces_and_dates_file(self):
        with open(self.path, "w") as fh:
            fh.write("old")
        write_atomically(self.path, self.write("new"), data_read_at=1000.0)
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "new")
        self.assertEqual(os.path.getmtime(self.path), 1000.0)
        self.assertTrue(os.stat(self.path).st_mode & stat.S_IROTH)   # readable by other users
        self.assertEqual(os.listdir(self.tmp.name), ["table.txt"])

    def test_failed_write_leaves_old_file(self):
        with open(self.path, "w") as fh:
            fh.write("old")

        def fail(tmp):
            with open(tmp, "w") as fh:
                fh.write("partial")
            raise RuntimeError("disk full")
        with self.assertRaises(RuntimeError):
            write_atomically(self.path, fail, data_read_at=1000.0)
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "old")
        self.assertEqual(os.listdir(self.tmp.name), ["table.txt"])


if __name__ == "__main__":
    unittest.main()
