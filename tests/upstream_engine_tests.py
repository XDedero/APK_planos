"""Run document/geometry fidelity tests against the copied Android engine."""
import json,sys,tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'python'))
from android_runtime import engine
with tempfile.TemporaryDirectory() as directory:
    try:
        engine.initialize(directory,json.dumps({'apiBase':'https://test.supabase.co/functions/v1/mobile-api'}))
        import mobileApp
        # Test code is read only from the original tree; implementation imports
        # use the Android snapshot first. No original project data is opened.
        mobileApp.__path__.append(str(ROOT.parent/'proyectomobile/mobileApp'))
        from django.test.runner import DiscoverRunner
        labels=['mobileApp.test_workbook_fidelity','mobileApp.test_pdf','mobileApp.test_dxf_detection',
                'mobileApp.test_plan_workbook','mobileApp.test_button_descriptions','mobileApp.test_sectors',
                'mobileApp.test_plan_actions','mobileApp.test_motor_forms','mobileApp.test_motor_library']
        failures=DiscoverRunner(verbosity=1).run_tests(labels)
    finally:
        from django.db import connections
        import logging
        connections.close_all()
        logging.shutdown()
raise SystemExit(bool(failures))
