import argparse
import hashlib
import json
import tomllib
from email.parser import BytesParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile


def validate_agent_wheel(root: Path, content: bytes) -> dict:
    from io import BytesIO

    project = tomllib.loads((root / "agents" / "pyproject.toml").read_text())["project"]
    backend = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    expected = f"{project['name']}=={project['version']}"
    if backend["optional-dependencies"]["agent-bindings"] != [expected]:
        raise ValueError("Backend agent-bindings pin does not match the agent project")
    sources = {
        path.relative_to(root / "agents").as_posix(): path.read_bytes()
        for path in (root / "agents" / "filewize_agents").rglob("*.py")
    }
    with ZipFile(BytesIO(content)) as wheel:
        names = wheel.namelist()
        if len(set(names)) != len(names):
            raise ValueError("Duplicate wheel members")
        metadata = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise ValueError("Expected one canonical agent wheel distribution")
        prefix = f"filewize_hosted_agents-{project['version']}.dist-info/"
        if metadata[0] != f"{prefix}METADATA" or any(
            name not in sources
            and name not in {f"{prefix}{part}" for part in ("METADATA", "WHEEL", "RECORD")}
            for name in names
        ):
            raise ValueError("Unexpected wheel members")
        fields = BytesParser().parsebytes(wheel.read(metadata[0]))
        if (
            fields["Name"] != project["name"]
            or fields["Version"] != project["version"]
            or sorted((fields["Requires-Python"] or "").split(","))
            != sorted(project["requires-python"].split(","))
            or sorted(fields.get_all("Requires-Dist", [])) != sorted(project["dependencies"])
        ):
            raise ValueError("Agent wheel metadata/dependencies do not match current source")
        actual_sources = {name for name in names if name.endswith(".py")}
        if actual_sources != set(sources) or any(
            wheel.read(name) != body for name, body in sources.items()
        ):
            raise ValueError("Agent wheel source is stale or unexpected; rebuild from agents")
    return {
        "distribution": project["name"],
        "version": project["version"],
        "wheel_sha256": hashlib.sha256(content).hexdigest(),
        "source_sha256": {
            name: hashlib.sha256(body).hexdigest() for name, body in sorted(sources.items())
        },
    }


def package_workflow(
    root: Path,
    destination: Path,
    agent_wheel: Path | None = None,
    *,
    cloud: bool = False,
    prebuilt_dependencies: Path | None = None,
):
    wheel_bytes = agent_wheel.read_bytes() if agent_wheel else None
    manifest = validate_agent_wheel(root, wheel_bytes) if wheel_bytes is not None else None
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    dependencies = []
    if prebuilt_dependencies is not None:
        if prebuilt_dependencies.is_symlink() or not prebuilt_dependencies.is_dir():
            raise ValueError("Prebuilt dependencies must be a directory")
        for source in sorted(prebuilt_dependencies.rglob("*")):
            if source.is_symlink():
                raise ValueError("Prebuilt dependencies must not contain symlinks")
            if source.is_file() and "__pycache__" not in source.parts and source.suffix != ".pyc":
                dependencies.append(source)
        if not dependencies:
            raise ValueError("Prebuilt dependencies must not be empty")
    destination.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, suffix=".zip", delete=False) as temporary:
        staging = Path(temporary.name)
    try:
        with ZipFile(staging, "w", ZIP_DEFLATED) as package:
            workflow = root / "services" / "workflow"
            package.write(workflow / "function_app.py", "function_app.py")
            package.write(workflow / ("host.cloud.json" if cloud else "host.json"), "host.json")
            for source in (root / "backend" / "filewize").rglob("*"):
                if source.is_file() and source.suffix in {".py", ".sql"}:
                    package.write(source, source.relative_to(root / "backend").as_posix())
            if agent_wheel:
                name = f"packages/{agent_wheel.name}"
                package.writestr(name, wheel_bytes)
                package.writestr(
                    "requirements.txt", "\n".join([*project["dependencies"], f"./{name}", ""])
                )
                package.writestr("agent-bindings-manifest.json", json.dumps(manifest, indent=2))
            else:
                package.write(root / "requirements.lock", "requirements.txt")
            for source in dependencies:
                relative = source.relative_to(prebuilt_dependencies).as_posix()
                package.write(source, f".python_packages/lib/site-packages/{relative}")
        staging.replace(destination)
    finally:
        staging.unlink(missing_ok=True)


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent-wheel", type=Path)
    parser.add_argument("--cloud", action="store_true", help="Package the isolated cloud workflow")
    parser.add_argument(
        "--prebuilt-dependencies",
        type=Path,
        help="Include Linux Python dependencies for a ready-to-run cloud package",
    )
    args = parser.parse_args()
    if args.prebuilt_dependencies and not args.cloud:
        parser.error("--prebuilt-dependencies requires --cloud")
    suffix = "-agent-bindings" if args.agent_wheel else ""
    destination = root / ".local" / f"workflow{'-cloud' if args.cloud else ''}{suffix}.zip"
    package_workflow(
        root,
        destination,
        args.agent_wheel,
        cloud=args.cloud,
        prebuilt_dependencies=args.prebuilt_dependencies,
    )
    print(f"Prepared .local\\{destination.name}; no upload or deployment performed.")


if __name__ == "__main__":
    main()
