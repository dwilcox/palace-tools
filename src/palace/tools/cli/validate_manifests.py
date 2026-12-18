import json
from pathlib import Path
from textwrap import indent

import typer
from pydantic import ValidationError

from palace.tools.models.internal.rwpm_audio.audiobook import Audiobook
from palace.tools.support.audiobook_check import validation_findings
from palace.tools.utils.typer import run_typer_app_as_main

app = typer.Typer()


def main() -> None:
    run_typer_app_as_main(app, prog_name="validate-audiobook-manifests")


@app.command()
def command(
    manifest_dir: Path = typer.Argument(
        exists=True,
        readable=True,
        file_okay=False,
        dir_okay=True,
        help="Directory to look for manifests in. All .json "
        "files in this directory and its subdirectories will be processed.",
    ),
    language: str = typer.Option(
        None,
        "--language",
        "-l",
        help="Language code to filter by (en, da, es, etc)",
        metavar="LANG",
    ),
) -> None:
    for manifest_file in manifest_dir.rglob("*.json"):
        errors: list[str] = []
        try:
            audiobook = Audiobook.from_manifest_file(manifest_file)
            errors.extend(f.technical for f in validation_findings(audiobook))
        except ValidationError as e:
            errors.append(f"{e}")

        if errors:
            manifest_raw = json.loads(manifest_file.read_text())
            manifest_metadata = manifest_raw.get("metadata", {})
            manifest_identifier = manifest_metadata.get("identifier")
            manifest_language = manifest_metadata.get("language")

            if manifest_language and language and manifest_language != language:
                continue

            if manifest_identifier and not manifest_identifier.startswith("urn:isbn:"):
                continue

            print(f"File: {manifest_file} ({manifest_language})")
            for key, value in manifest_metadata.items():
                if key in {
                    "identifier",
                    "title",
                    "subtitle",
                    "author",
                    "publisher",
                }:
                    print(f"  {str(key).capitalize()}: {value}")
            print("\n".join(indent(e, "     ") for e in errors))
            print()


if __name__ == "__main__":
    main()
