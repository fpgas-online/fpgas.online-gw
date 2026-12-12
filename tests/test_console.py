import os

import pytest

from fpgas_online_gw import console

ADDRESS = "10.21.1.4"


def row(number):
    return f"2026-12-12T13:00:{number:02}.000000+10:30 line {number}"


def store(directory, *numbers, name=f"{ADDRESS}.log"):
    (directory / name).write_text("".join(f"{row(n)}\n" for n in numbers))


def texts(answer):
    return [line["text"] for line in answer.lines]


def test_the_newest_lines_oldest_first(tmp_path):
    store(tmp_path, 1, 2, 3)
    answer = console.newest(tmp_path, ADDRESS, 2)
    assert answer == console.Console("received", [
        {"received": "2026-12-12T13:00:02.000000+10:30", "text": "line 2"},
        {"received": "2026-12-12T13:00:03.000000+10:30", "text": "line 3"}], older=True)


def test_all_there_is(tmp_path):
    store(tmp_path, 1, 2)
    answer = console.newest(tmp_path, ADDRESS, 2)
    assert (texts(answer), answer.older) == (["line 1", "line 2"], False)


def test_the_text_is_kept_as_it_is(tmp_path):
    (tmp_path / f"{ADDRESS}.log").write_bytes(b"2026-12-12T13:00:01+10:30   two  spaces \xff\n")
    assert texts(console.newest(tmp_path, ADDRESS, 5)) == ["  two  spaces �"]


def test_lines_from_before_the_files_were_turned_over(tmp_path):
    store(tmp_path, 3, 4)
    store(tmp_path, 1, 2, name=f"{ADDRESS}.log.1")
    assert texts(console.newest(tmp_path, ADDRESS, 3)) == ["line 2", "line 3", "line 4"]


def test_only_the_turned_over_file_is_there(tmp_path):
    store(tmp_path, 1, 2, name=f"{ADDRESS}.log.1")
    assert texts(console.newest(tmp_path, ADDRESS, 3)) == ["line 1", "line 2"]


def test_a_file_turned_over_while_it_is_read_is_not_given_twice(tmp_path):
    store(tmp_path, 1, 2)
    (tmp_path / f"{ADDRESS}.log.1").hardlink_to(tmp_path / f"{ADDRESS}.log")  # the same file under both names
    assert texts(console.newest(tmp_path, ADDRESS, 9)) == ["line 1", "line 2"]


def test_a_compressed_file_is_older_lines(tmp_path):
    store(tmp_path, 1)
    (tmp_path / f"{ADDRESS}.log.2.gz").write_bytes(b"")
    assert console.newest(tmp_path, ADDRESS, 5).older is True


def test_a_long_file_is_read_from_its_end(tmp_path, monkeypatch):
    monkeypatch.setattr(console, "READ_BYTES", 2 * len(row(1)) + 10)
    store(tmp_path, 10, 11, 12, 13)
    store(tmp_path, 1, name=f"{ADDRESS}.log.1")
    answer = console.newest(tmp_path, ADDRESS, 4)
    assert (texts(answer), answer.older) == (["line 12", "line 13"], True)


def test_a_line_still_being_written_is_left_for_the_next_reading(tmp_path):
    (tmp_path / f"{ADDRESS}.log").write_text(f"{row(1)}\n2026-12-1")
    assert texts(console.newest(tmp_path, ADDRESS, 5)) == ["line 1"]


def test_no_receiver():
    assert console.newest(None, ADDRESS, 5) == console.Console("not_set_up", None, False)


def test_nothing_received(tmp_path):
    store(tmp_path, 1, name="10.21.1.40.log")  # another port's
    assert console.newest(tmp_path, ADDRESS, 5) == console.Console("nothing_received", [], False)


def test_a_directory_that_went_away_is_not_nothing_received(tmp_path):
    with pytest.raises(console.ConsoleError, match="cannot be reached"):
        console.newest(tmp_path / "gone", ADDRESS, 5)


def test_a_file_that_cannot_be_read(tmp_path):
    (tmp_path / f"{ADDRESS}.log").mkdir()  # open() fails for every user, root too
    with pytest.raises(console.ConsoleError, match="cannot be read"):
        console.newest(tmp_path, ADDRESS, 5)


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
@pytest.mark.parametrize("closed", ["console", "."])
def test_a_directory_that_was_closed_is_not_nothing_received(tmp_path, closed):
    directory = tmp_path / "console"
    directory.mkdir()
    (tmp_path / closed).chmod(0)
    try:
        with pytest.raises(console.ConsoleError, match="cannot be reached|may not be read"):
            console.newest(directory, ADDRESS, 5)
    finally:
        (tmp_path / closed).chmod(0o755)


def test_an_older_file_that_cannot_be_looked_for_is_an_error(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    with pytest.raises(console.ConsoleError, match="cannot be reached"):
        console._exists(tmp_path / "file" / "below")  # "not a directory" is not "no such file"
    assert console._exists(tmp_path / "none") is False


@pytest.mark.parametrize("bad", ["no time here", "2026-12-12T13:00:01 no offset", "2026-12-12T13:00:01+10:30", ""])
def test_a_line_not_in_the_receivers_form(tmp_path, bad):
    (tmp_path / f"{ADDRESS}.log").write_text(f"{bad}\n{row(1)}\n")
    with pytest.raises(console.ConsoleError, match="line 2 from the end"):
        console.newest(tmp_path, ADDRESS, 5)
