"""Compatibility entry point for the ILP baseline.

The formulation itself lives in ``ilp_planner.py`` (same directory), which
mirrors ``deployment_planner.evaluate()`` term by term. This module only keeps
the historical file name working:

    python ILP_baseline.py
    python ILP_baseline.py smart_surveillance
    python ILP_baseline.py --time-limit-ms 60000
"""

from ilp_planner import main

if __name__ == "__main__":
    main()