"""Packaging configuration for manga-translator-ui-cli."""

from setuptools import find_namespace_packages, setup

setup(
    name="manga-translator-ui-cli",
    version="1.0.0",
    description="CLI-Anything harness for manga-translator-ui with low-token TSV and GemLatch workflows.",
    python_requires=">=3.10",
    packages=find_namespace_packages(include=["cli_anything.*"]),
    install_requires=[
        "click>=8.0.0",
        "prompt-toolkit>=3.0.0",
    ],
    package_data={
        "cli_anything.manga_translator": ["skills/*.md"],
    },
    include_package_data=True,
    entry_points={
        "console_scripts": [
            "manga-translator-ui-cli=cli_anything.manga_translator.manga_translator_cli:main",
        ],
    },
    zip_safe=False,
)
