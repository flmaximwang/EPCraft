"""Run the full EPCraft regression suite from a checkout."""

from .cli import (test_cli, test_lane_mapping_workflow, test_mapping_versions,
                  test_pipeline, test_workflow)
from .core import test_core
from .core import test_layout
from .densitometry import test_ep4xa_acceptance
from .gel import test_lane_mapping, test_lane_warp_acceptance, test_marker_redetect, test_warp
from .vc import test_workbench_io


def main():
    test_core.run()
    test_layout.run()
    test_cli.run()
    test_workbench_io.run()
    test_workflow.run()
    test_pipeline.run()
    test_ep4xa_acceptance.run()
    test_marker_redetect.selftest()
    test_lane_mapping.run()
    test_lane_mapping_workflow.run()
    test_mapping_versions.run()
    test_lane_warp_acceptance.run()
    test_warp.run()


if __name__ == "__main__":
    main()
