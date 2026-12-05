import logging

# Keep test output quiet; assertLogs still captures records.
logging.getLogger("symphony").addHandler(logging.NullHandler())
logging.getLogger("symphony").propagate = False
