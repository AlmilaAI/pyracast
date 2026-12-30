from threading import Event

# Set when this worker process is told to stop. A job that takes one piece of work after another
# ends after the one in hand, and the release need not wait for the rest.
DRAINING = Event()
