import asyncio


async def wait_for_poll(started, interval, changed):
    loop = asyncio.get_running_loop()
    while (remaining := started + interval() - loop.time()) > 0:
        try:
            await asyncio.wait_for(changed.wait(), timeout=remaining)
        except TimeoutError:
            return
        changed.clear()
