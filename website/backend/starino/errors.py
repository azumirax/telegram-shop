class Problem(Exception):
    """خطای قابل نمایش به مشتری، بدون داده خصوصی."""

    def __init__(self, status: int, code: str, message: str, *, persist: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.persist = persist
