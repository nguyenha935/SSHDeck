"""How much may wait for the pages of one account.

Engine.IO keeps every answer until the page takes it, without a limit: a page
that asks and never reads would fill the server's memory for every account.
"""

import queue

import config
from .audit_logger import log_warning

# All pages of an account together. A file opened in the editor is the largest
# single answer, and JSON writes some characters as six.
ACCOUNT_LIMIT = max(32 * 1024 * 1024, 6 * config.MAX_EDITOR_FILE_SIZE)
# What is taken at once to be sent. Until it has left it is held as well.
BATCH = 1024 * 1024
# What a packet costs beside its text: thousands of tiny answers add up too.
PACKET_OVERHEAD = 1024


def _size(packet):
    data = getattr(packet, 'data', None)
    return PACKET_OVERHEAD + (len(data) if isinstance(data, (str, bytes)) else 0)


def count_page_queues(socketio):
    """Give every page of this server a queue that knows how much it holds."""
    eio = socketio.server.eio

    class PageQueue(type(eio.create_queue())):

        def _init(self, maxsize):
            super()._init(maxsize)
            self.waiting = 0
            self.taken = 0

        def _put(self, packet):
            super()._put(packet)
            self.waiting += _size(packet)

        def _get(self):
            packet = super()._get()
            self.waiting -= _size(packet)
            self.taken += _size(packet)
            return packet

        def get(self, block=True, timeout=None):
            # Engine.IO waits for the first packet of a batch, not for the rest.
            if block:
                self.taken = 0
            elif self.taken >= BATCH:
                raise queue.Empty
            return super().get(block, timeout)

        def held(self):
            return self.waiting + self.taken

        def clear(self):
            while self.qsize():
                self._get()
                self.task_done()

    eio.create_queue = PageQueue


def close_page(socketio, sid, room, page):
    """End a page's connection and free what waits for it. Its browser opens a
    new one."""
    # Out of the room first: closing waits for the disconnect handlers, and its
    # queue would go on growing until they are done.
    socketio.server.leave_room(sid, room)
    page.queue.clear()
    socketio.start_background_task(page.close, wait=False, abort=True)


def keep_within_limit(socketio, user_id):
    """Close the account's fullest pages while more than ACCOUNT_LIMIT waits."""
    server = socketio.server
    room = f'user_{user_id}'
    pages = {}
    for sid, eio_sid in server.manager.get_participants('/', room):
        page = server.eio.sockets.get(eio_sid)
        if page is not None and not (page.closing or page.closed):
            pages[eio_sid] = (page.queue.held(), sid, page)
    total = sum(held for held, _sid, _page in pages.values())
    while total > ACCOUNT_LIMIT:
        held, sid, page = pages.pop(max(pages, key=lambda key: pages[key][0]))
        total -= held
        log_warning("Closed a page that does not take its answers",
                    room=room, waiting=held)
        close_page(socketio, sid, room, page)
