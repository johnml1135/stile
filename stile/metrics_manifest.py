"""The pinned components of the metrics stack: one table of versions, download URLs and sha256 digests.

`stile install` downloads each archive (or raw binary) to `<share>/metrics-bin/<name>-<version>/`, verifies the sha256
below and refuses on a mismatch. Digests come from each project's own published checksum file (named per component)
and were checked against the downloaded bytes on 2026-12-14. To bump a component, change its version, url and sha256
together; the old folder is left in place and `stile heal` does not delete it.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Component:
    name: str  # also the folder prefix and the doctor label
    version: str  # as `binary --version` prints it (without a leading v)
    url: str
    sha256: str  # of the downloaded file (the archive, or the raw binary when `member` is empty)
    binary: str  # the executable's file name inside the folder
    member: str = ""  # the path of the executable inside the tar.gz; empty = the download is the executable
    checksums: str = ""  # where the project publishes the digest (documentation)
    version_flag: str = "--version"

    @property
    def folder(self) -> str:
        return f"{self.name}-{self.version}"


_VM = "https://github.com/VictoriaMetrics/VictoriaMetrics/releases/download/v1.158.0"

COMPONENTS: tuple[Component, ...] = (
    Component("victoria-metrics", "1.158.0", f"{_VM}/victoria-metrics-linux-amd64-v1.158.0.tar.gz",
              "e79ed8a7f4c83d5ec11f14e701120ed79d6724a8d613b82c3bcc1505edb0c311", "victoria-metrics-prod",
              member="victoria-metrics-prod", checksums=f"{_VM}/victoria-metrics-linux-amd64-v1.158.0_checksums.txt",
              version_flag="-version"),
    Component("vmalert", "1.158.0", f"{_VM}/vmutils-linux-amd64-v1.158.0.tar.gz",
              "1da7a2f0011b1ef80dce5b5fd58e5b1d9f864088802785ba63b7d92f950b5334", "vmalert-prod",
              member="vmalert-prod", checksums=f"{_VM}/vmutils-linux-amd64-v1.158.0_checksums.txt",
              version_flag="-version"),
    Component("node_exporter", "1.13.1",
              "https://github.com/prometheus/node_exporter/releases/download/v1.13.1/node_exporter-1.13.1.linux-amd64.tar.gz",
              "5c00c5234f1ee45900b25539a5a0ab82146a098c15c16a4ec3bc855b597a6477", "node_exporter",
              member="node_exporter-1.13.1.linux-amd64/node_exporter",
              checksums="https://github.com/prometheus/node_exporter/releases/download/v1.13.1/sha256sums.txt"),
    Component("process-exporter", "0.8.7",
              "https://github.com/ncabatoff/process-exporter/releases/download/v0.8.7/process-exporter-0.8.7.linux-amd64.tar.gz",
              "6d274cca5e94c6a25e55ec05762a472561859ce0a05b984aaedb67dd857ceee2", "process-exporter",
              member="process-exporter-0.8.7.linux-amd64/process-exporter",
              checksums="https://github.com/ncabatoff/process-exporter/releases/download/v0.8.7/checksums.txt",
              version_flag="-version"),
    Component("cadvisor", "0.61.1",
              "https://github.com/google/cadvisor/releases/download/v0.61.1/cadvisor-v0.61.1-linux-amd64",
              "6d7cbf3324c48bc122cd246845cb0ae682fa32145e80c8bc37f3a6f6047e97a3", "cadvisor",
              checksums="the release page's asset digest (sha256:6d7cbf33...97a3)"),
)


def by_name(name: str) -> Component:
    return next(c for c in COMPONENTS if c.name == name)
