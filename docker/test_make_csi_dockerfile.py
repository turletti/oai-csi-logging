"""Tests of make_csi_dockerfile.py: python3 -m unittest docker/test_make_csi_dockerfile.py"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from make_csi_dockerfile import make

OAI = """ARG UBUNTU_IMAGE=ubuntu:noble
FROM ran-base:latest AS gnb-base

FROM ran-build:latest AS gnb-build

FROM ${UBUNTU_IMAGE} AS oai-gnb
RUN apt-get install --yes libzmq5
COPY --from=gnb-base /usr/local/lib/libuhd.so.4.11.0 /usr/local/lib
WORKDIR /opt/oai-gnb
ENTRYPOINT ["/tini", "--", "/opt/oai-gnb/bin/entrypoint.sh"]
CMD ["/opt/oai-gnb/bin/nr-softmodem"]
"""


class MakeCsiDockerfile(unittest.TestCase):
    def test_csi_variant(self):
        out = make(OAI, "Dockerfile.gNB.ubuntu", "ran-build-csi", "oai-gnb-csi").splitlines()
        self.assertIn("FROM ran-build-csi:latest AS gnb-build", out)
        final = out.index("FROM ${UBUNTU_IMAGE} AS oai-gnb-csi")
        self.assertIn("libjson-c5", out[final + 3])
        self.assertLess(out.index("RUN mkdir -p /data/csi && chmod 777 /data/csi"), out.index(OAI.splitlines()[9]))
        # The OAI lines are kept as they are (here the UHD version)
        self.assertIn("COPY --from=gnb-base /usr/local/lib/libuhd.so.4.11.0 /usr/local/lib", out)

    def test_fhi72_build_image(self):
        oai = OAI.replace("FROM ran-build:latest", "FROM ran-build-fhi72:latest")
        out = make(oai, "Dockerfile.gNB.fhi72.ubuntu", "ran-build-fhi72-csi", "oai-gnb-fhi72-csi")
        self.assertIn("FROM ran-build-fhi72-csi:latest AS gnb-build\n", out)

    def test_changed_structure_is_an_error(self):
        for broken in (
            OAI.replace("AS gnb-build", "AS gnb-builder"),
            OAI.replace("ENTRYPOINT", "CMD"),
            OAI + 'ENTRYPOINT ["/bin/sh"]\n',
        ):
            with self.assertRaises(ValueError):
                make(broken, "Dockerfile", "ran-build-csi", "oai-gnb-csi")


if __name__ == "__main__":
    unittest.main()
