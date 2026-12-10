import dataclasses
import subprocess

AUTHOR = "sam <sam@ocrwiki.local>"


def run_git(cwd, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def with_remote(settings, remote):
    return dataclasses.replace(settings, data_remote=str(remote))
