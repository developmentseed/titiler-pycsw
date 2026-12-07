"""Keep the README and the Helm chart in step with settings.py."""

from pathlib import Path

import pytest

from titiler.pycsw.settings import (
    ApiSettings,
    CacheSettings,
    PyCSWSettings,
    RetrySettings,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIGMAP = ROOT / "deployment/helm/titiler-pycsw/templates/configmap.yaml"

ENV_VARS = sorted(
    (cls.model_config["env_prefix"] + field).upper()
    for cls in (ApiSettings, PyCSWSettings, CacheSettings, RetrySettings)
    for field in cls.model_fields
)


@pytest.mark.parametrize("env_var", ENV_VARS)
def test_setting_documented_in_readme(env_var):
    assert f"`{env_var}`" in (ROOT / "README.md").read_text()


@pytest.mark.parametrize("env_var", ENV_VARS)
def test_setting_exposed_by_helm_chart(env_var):
    assert f'"{env_var}"' in CONFIGMAP.read_text() or (
        f"{env_var}:" in CONFIGMAP.read_text()
    )


def test_chart_app_version_matches_package():
    from titiler.pycsw import __version__

    chart = (ROOT / "deployment/helm/titiler-pycsw/Chart.yaml").read_text()
    assert f'appVersion: "{__version__}"' in chart
