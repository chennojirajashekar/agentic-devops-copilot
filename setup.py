"""Setup configuration for Agentic DevOps Copilot."""
from pathlib import Path

from setuptools import find_packages, setup

_DEV_PACKAGES = ("pytest", "flake8", "black", "isort")

requirements_path = Path(__file__).parent / "requirements.txt"
with requirements_path.open(encoding="utf-8") as fh:
    all_requires = [
        line.strip()
        for line in fh
        if line.strip() and not line.strip().startswith("#")
    ]

install_requires = [
    req for req in all_requires if not req.lower().startswith(_DEV_PACKAGES)
]
dev_requires = [
    req for req in all_requires if req.lower().startswith(_DEV_PACKAGES)
]

setup(
    name="agentic-devops-copilot",
    version="1.0.0",
    author="Chennoji Rajashekar",
    description="AI-powered multi-agent system for automating incident response on Azure",
    packages=find_packages(exclude=("tests*",)),
    python_requires=">=3.10",
    install_requires=install_requires,
    extras_require={"dev": dev_requires},
    entry_points={
        "console_scripts": [
            "agentic-devops=main:main",
        ],
    },
    classifiers=[
        "Development Status :: 4 - Beta",
        "Intended Audience :: Developers",
        "License :: OSI Approved :: MIT License",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
    ],
)
