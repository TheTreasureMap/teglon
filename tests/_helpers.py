import importlib
import sys
import types
from configparser import RawConfigParser
from unittest import mock


def import_without_db(module_name):
    """Import a module that does `from Database_Helpers import ...` even when the MySQL drivers aren't
    installed (the tests patch query_db/delete_rows on the module anyway)."""
    stub = types.ModuleType("web.src.utilities.Database_Helpers")
    stub.query_db = stub.delete_rows = stub.batch_insert = stub.bulk_upload = \
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("unpatched DB call"))
    stub.config = RawConfigParser()
    try:
        return importlib.import_module(module_name)
    except ImportError:
        with mock.patch.dict(sys.modules, {"web.src.utilities.Database_Helpers": stub}):
            sys.modules.pop(module_name, None)
            return importlib.import_module(module_name)
