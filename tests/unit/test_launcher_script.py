from pathlib import Path


def test_launcher_resolves_its_own_directory_without_a_hardcoded_corrupted_path() -> None:
    project_root = Path(__file__).parents[2]
    launcher = next(project_root.glob("*.cmd"))
    script = launcher.read_text(encoding="utf-8")

    assert "%~dp0" in script
    assert "????" not in script
    assert ".venv" not in script
    assert "app.launcher" in script
    assert "-WorkingDirectory $projectRoot" in script
