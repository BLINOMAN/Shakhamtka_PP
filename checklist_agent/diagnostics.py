import logging
from logging.handlers import RotatingFileHandler
from .config import ROOT
log = logging.getLogger('agent.diagnostics')
if not log.handlers:
    directory = ROOT / 'data' / 'logs'
    directory.mkdir(parents=True, exist_ok=True)
    import time
    for old in directory.glob('processing.log*'):
        if old.stat().st_mtime < time.time()-7*86400:
            old.unlink()
    handler = RotatingFileHandler(directory / 'processing.log', maxBytes=2*1024*1024, backupCount=7, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    log.addHandler(handler)
    log.setLevel(logging.WARNING)
