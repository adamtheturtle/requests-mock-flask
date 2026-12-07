#!/usr/bin/env python3
"""Configuration for Sphinx."""

import importlib.metadata
from pathlib import Path

from packaging.specifiers import Specifier, SpecifierSet
from sphinx_pyproject import SphinxConfig

_pyproject_file = Path(__file__).parent.parent.parent / "pyproject.toml"
_config_overrides: dict[str, None] = {"version": None}
_pyproject_config = SphinxConfig(
    pyproject_file=_pyproject_file,
    config_overrides=_config_overrides,
)

project = _pyproject_config.name
author = _pyproject_config.author

extensions = [
    "sphinx.ext.coverage",
    "myst_parser",
    "sphinx_copybutton",
    "sphinx.ext.autodoc",
    "sphinx.ext.napoleon",
    "sphinxcontrib.spelling",
    "sphinxcontrib.towncrier.ext",
    "sphinx_substitution_extensions",
]

# Render the unreleased ``newsfragments/`` entries into
# ``docs/source/unreleased.md`` so the Sphinx spelling, doc-build and
# link-checking gates cover the prose before it is assembled into
# the versioned Markdown notes at release time.
towncrier_draft_autoversion_mode = "draft"
towncrier_draft_include_empty = True
towncrier_draft_working_directory = f"{_pyproject_file.parent}"

# Add any paths that contain templates here, relative to this directory.
templates_path = ["_templates"]

project_copyright = f"%Y, {author}"

# Exclude the prompt from copied code with sphinx_copybutton.
# https://sphinx-copybutton.readthedocs.io/en/latest/use.html#automatic-exclusion-of-prompts-from-the-copies.
copybutton_exclude = ".linenos, .gp"

project_metadata: importlib.metadata.PackageMetadata = (
    importlib.metadata.metadata(distribution_name=project)
)
requires_python = project_metadata["Requires-Python"]
specifiers: SpecifierSet = SpecifierSet(specifiers=requires_python)
specifier: Specifier
(specifier,) = specifiers
if specifier.operator != ">=":
    msg = (
        f"We only support '>=' for Requires-Python, got {specifier.operator}."
    )
    raise ValueError(msg)
minimum_python_version = specifier.version

html_theme = "furo"
html_title = project
html_show_copyright = False
html_show_sphinx = False
html_show_sourcelink = False
html_theme_options = {
    "sidebar_hide_name": False,
    "source_repository": "https://github.com/adamtheturtle/requests-mock-flask/",
    "source_branch": "main",
    "source_directory": "docs/source/",
}

# Output file base name for HTML help builder.
htmlhelp_basename = "requestsmockflaskdoc"

spelling_word_list_filename = "../../spelling_private_dict.txt"

rst_prolog = f"""
.. |project| replace:: {project}
.. |minimum-python-version| replace:: {minimum_python_version}
.. |github-owner| replace:: adamtheturtle
.. |github-repository| replace:: requests-mock-flask
"""

coverage_modules = ["requests_mock_flask"]
