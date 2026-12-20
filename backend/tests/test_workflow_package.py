import hashlib
import json
import runpy
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

packager = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "tools" / "package-workflow.py")
)
WORKFLOW_DIR = Path(__file__).resolve().parents[2] / "services" / "workflow"


@pytest.fixture
def package_root(tmp_path):
    files = {
        "pyproject.toml": (
            '[project]\ndependencies = ["fastapi>=0.121,<1"]\n'
            '[project.optional-dependencies]\nagent-bindings = ["filewize-hosted-agents==0.1.1"]\n'
        ),
        "agents/pyproject.toml": (
            '[project]\nname = "filewize-hosted-agents"\nversion = "0.1.1"\n'
            'requires-python = ">=3.13,<3.14"\ndependencies = ["pydantic==2.13.4"]\n'
        ),
        "agents/filewize_agents/contracts.py": "CONTRACT = 'submission-v1'\n",
        "backend/filewize/contracts.py": "CONTRACT = 'backend-v1'\n",
        "services/workflow/function_app.py": "app = None\n",
        "services/workflow/host.json": "{}",
        "requirements.lock": "fastapi==0.135.4\n",
    }
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, newline="\n")
    return tmp_path


def wheel_bytes(*, version="0.1.1", body=b"CONTRACT = 'submission-v1'\n", extra=None):
    stream = BytesIO()
    with ZipFile(stream, "w") as wheel:
        wheel.writestr(
            f"filewize_hosted_agents-{version}.dist-info/METADATA",
            f"Name: filewize-hosted-agents\nVersion: {version}\n"
            "Requires-Python: <3.14,>=3.13\nRequires-Dist: pydantic==2.13.4\n\n",
        )
        wheel.writestr("filewize_agents/contracts.py", body)
        if extra:
            wheel.writestr(extra, "unexpected")
    return stream.getvalue()


def test_current_wheel_packaged_with_exact_contract_and_hash_manifest(package_root):
    wheel = package_root / "filewize_hosted_agents-0.1.1-py3-none-any.whl"
    content = wheel_bytes()
    wheel.write_bytes(content)
    destination = package_root / ".local" / "workflow-agent-bindings.zip"
    packager["package_workflow"](package_root, destination, wheel)
    with ZipFile(destination) as package:
        assert package.read(f"packages/{wheel.name}") == content
        manifest = json.loads(package.read("agent-bindings-manifest.json"))
        assert manifest["version"] == "0.1.1"
        assert manifest["wheel_sha256"] == hashlib.sha256(content).hexdigest()
        assert (
            manifest["source_sha256"]["filewize_agents/contracts.py"]
            == hashlib.sha256(b"CONTRACT = 'submission-v1'\n").hexdigest()
        )
        assert package.read("requirements.txt").decode().splitlines() == [
            "fastapi>=0.121,<1",
            f"./packages/{wheel.name}",
        ]
        assert package.read("filewize/contracts.py") == b"CONTRACT = 'backend-v1'\n"
        assert package.read("host.json") == b"{}"


def test_cloud_package_uses_isolated_hub_without_changing_the_existing_workflow(package_root):
    cloud_host = (WORKFLOW_DIR / "host.cloud.json").read_bytes()
    (package_root / "services" / "workflow" / "host.cloud.json").write_bytes(cloud_host)
    destination = package_root / ".local" / "workflow-cloud.zip"

    packager["package_workflow"](package_root, destination, cloud=True)

    with ZipFile(destination) as package:
        assert package.read("host.json") == cloud_host
    settings = json.loads(cloud_host)
    durable = settings["extensions"]["durableTask"]
    legacy = json.loads((WORKFLOW_DIR / "host.json").read_text())["extensions"]["durableTask"]
    assert durable["hubName"] != legacy["hubName"]
    assert durable["storageProvider"] == legacy["storageProvider"]
    assert settings["extensionBundle"]["version"] == "[4.*, 5.0.0)"
    assert (package_root / "services" / "workflow" / "host.json").read_text() == "{}"


def test_cloud_package_can_include_prebuilt_linux_dependencies(package_root):
    cloud_host = (WORKFLOW_DIR / "host.cloud.json").read_bytes()
    (package_root / "services" / "workflow" / "host.cloud.json").write_bytes(cloud_host)
    dependencies = package_root / "dependencies"
    (dependencies / "example").mkdir(parents=True)
    (dependencies / "example" / "__init__.py").write_text("VALUE = 1\n", newline="\n")
    (dependencies / "example" / "cached.pyc").write_bytes(b"cache")
    destination = package_root / ".local" / "workflow-cloud.zip"

    packager["package_workflow"](
        package_root, destination, cloud=True, prebuilt_dependencies=dependencies
    )

    with ZipFile(destination) as package:
        assert package.read(".python_packages/lib/site-packages/example/__init__.py") == (
            b"VALUE = 1\n"
        )
        assert not any(name.endswith(".pyc") for name in package.namelist())
        assert package.read("host.json") == cloud_host


def test_invalid_prebuilt_dependencies_do_not_replace_package(package_root):
    destination = package_root / ".local" / "workflow-cloud.zip"
    destination.parent.mkdir()
    destination.write_bytes(b"previous-verified-package")

    with pytest.raises(ValueError, match="must be a directory"):
        packager["package_workflow"](
            package_root, destination, prebuilt_dependencies=package_root / "missing"
        )

    assert destination.read_bytes() == b"previous-verified-package"


@pytest.mark.parametrize(
    "content,error",
    [
        (wheel_bytes(version="0.1.0"), "Unexpected wheel members"),
        (wheel_bytes(body=b"CONTRACT = 'old'\n"), "source is stale"),
        (wheel_bytes(extra="filewize_agents/unexpected.py"), "Unexpected wheel members"),
        (wheel_bytes(extra="unsafe.pth"), "Unexpected wheel members"),
    ],
)
def test_invalid_wheel_never_replaces_existing_package(package_root, content, error):
    wheel = package_root / "candidate.whl"
    wheel.write_bytes(content)
    destination = package_root / ".local" / "workflow-agent-bindings.zip"
    destination.parent.mkdir()
    destination.write_bytes(b"previous-verified-package")
    with pytest.raises(ValueError, match=error):
        packager["package_workflow"](package_root, destination, wheel)
    assert destination.read_bytes() == b"previous-verified-package"
    assert list(destination.parent.iterdir()) == [destination]


def test_dependency_pin_mismatch_rejected(package_root):
    path = package_root / "pyproject.toml"
    path.write_text(path.read_text().replace("==0.1.1", "==0.1.0"))
    with pytest.raises(ValueError, match="pin does not match"):
        packager["validate_agent_wheel"](package_root, wheel_bytes())
