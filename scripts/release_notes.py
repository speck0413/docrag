"""Extract one tag's notes without changing the repository changelog."""
import re
import sys
from datetime import date
from pathlib import Path


def release_notes(changelog: str, version: str, tag_date: str) -> str:
    version = version.removesuffix("-dev")  # a development build carries the notes of the release it leads to
    sections = re.split(r"^## +", changelog, flags=re.MULTILINE)[1:]
    for section in sections:
        heading, _, body = section.partition("\n")
        match = re.fullmatch(rf"{re.escape(version)}(?:\s+[-–—]?\s*(Unreleased|\d{{4}}-\d{{2}}-\d{{2}}))?", heading)
        if not match:
            continue
        status = match[1]
        if not status:
            status, _, body = body.strip().partition("\n")
        stamp = date.fromisoformat(tag_date if status == "Unreleased" else status)
        if body.strip():
            return f"{stamp.isoformat()}\n\n{body.strip()}\n"
    raise ValueError(f"Add release notes for {version} to CHANGELOG.md before publishing.")


if __name__ == "__main__":
    version, tag_date, *bundle = sys.argv[1:]
    source = Path("CHANGELOG.md").read_text(encoding="utf-8")
    notes = release_notes(source, version, tag_date)
    if bundle:
        stamp = notes.splitlines()[0]
        heading = rf"(^## +{re.escape(version.removesuffix('-dev'))}\s+[-–—]?\s*)Unreleased$"
        dated = re.sub(heading, lambda m: m[1] + stamp, source, count=1, flags=re.MULTILINE)
        Path(bundle[0]).write_text(dated, encoding="utf-8")
    else:
        print(notes, end="")
