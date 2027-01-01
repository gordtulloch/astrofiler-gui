"""First start with no database: importing the catalog of an earlier AstroFiler folder."""
import configparser
import sqlite3

import pytest

from astrofiler.migrate_install import MigrationError, import_install


@pytest.fixture
def folders(tmp_path, monkeypatch):
    old, new = tmp_path / "astrofiler-gui", tmp_path / "AstroFiler"
    old.mkdir()
    new.mkdir()
    monkeypatch.setenv("ASTROFILER_HOME", str(new))
    monkeypatch.delenv("ASTROFILER_DB_PATH", raising=False)
    return old, new


def _old_catalog(folder):
    """A catalog whose last rows are still in the -wal file; the caller closes the connection."""
    connection = sqlite3.connect(folder / "astrofiler.db")
    connection.execute("PRAGMA journal_mode=wal")
    connection.execute("CREATE TABLE fitsFile (fitsFileName TEXT)")
    connection.executemany("INSERT INTO fitsFile VALUES (?)", [("Light/a.fits",), (str(folder / "b.fits"),)])
    connection.commit()
    return connection


def test_import_copies_catalog_and_settings_and_leaves_the_old_folder(folders):
    old, new = folders
    (old / "astrofiler.ini").write_text("[DEFAULT]\nrepo = REPOSITORY\ncompress_fits = true\n", encoding="utf-8")
    connection = _old_catalog(old)
    try:
        import_install(old)
    finally:
        connection.close()

    copy = sqlite3.connect(new / "astrofiler.db")
    names = [row[0] for row in copy.execute("SELECT fitsFileName FROM fitsFile")]
    copy.close()
    assert names == [(old.resolve() / "Light" / "a.fits").as_posix(), str(old / "b.fits")]

    settings = configparser.ConfigParser()
    settings.read(new / "astrofiler.ini", encoding="utf-8")
    assert settings["DEFAULT"]["repo"] == (old.resolve() / "REPOSITORY").as_posix() + "/"
    assert settings["DEFAULT"]["source"] == old.resolve().as_posix() + "/"
    assert settings["DEFAULT"]["compress_fits"] == "true"
    assert (old / "astrofiler.db").is_file()
    assert not list(new.glob("*.importing*"))


@pytest.mark.parametrize("content", [None, b"not a database"])
def test_import_rejects_a_folder_without_a_usable_catalog(folders, content):
    old, new = folders
    if content is not None:
        (old / "astrofiler.db").write_bytes(content)
    with pytest.raises(MigrationError):
        import_install(old)
    assert not list(new.iterdir())


def test_a_failed_upgrade_is_set_aside_so_the_next_start_asks_again(folders):
    old, new = folders
    (old / "astrofiler.ini").write_text("[DEFAULT]\n", encoding="utf-8")
    _old_catalog(old).close()
    kept = import_install(old).set_aside()
    assert kept.is_file()
    assert not (new / "astrofiler.db").exists()
    assert not (new / "astrofiler.ini").exists()
