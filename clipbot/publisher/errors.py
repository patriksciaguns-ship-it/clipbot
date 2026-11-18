"""Errors shared by the uploaders and the publish loop."""


class PermanentUploadError(Exception):
    """An upload error that retrying will not fix (bad auth, quota, rejected video...).

    Any other exception raised by an uploader is treated as transient and retried.
    """
