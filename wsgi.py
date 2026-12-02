"""Entry point for hosting the site on a WSGI server such as PythonAnywhere.

PythonAnywhere's own WSGI configuration file should set the private settings first and then
import this module, for example:

    import os, sys
    os.environ["SECRET_KEY"] = "a long random string"
    os.environ["BEHIND_PROXY"] = "1"
    sys.path.insert(0, "/home/USERNAME/Mini-auction-System")
    from wsgi import application

See docs/DEPLOY_PYTHONANYWHERE.md for every step.
"""
from app import app as application
from db import DATABASE, init_db

# A brand-new server has no database yet: create the empty tables once (it does not load demo data).
if not DATABASE.exists():
    init_db()
