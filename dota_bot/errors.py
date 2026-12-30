class ApiError(Exception):
    def __init__(self, message, status=None, *, connection_failed=False, retry_after=0, transient=False):
        super().__init__(message)
        self.status = status
        self.connection_failed = connection_failed
        self.retry_after = retry_after
        self.transient = transient
