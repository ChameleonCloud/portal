import logging

LOG = logging.getLogger(__name__)


class EnforcementException(Exception):
    """Base enforcement Exception.
    To correctly use this class, inherit from it and define
    a 'msg_fmt' and 'code' properties.
    """

    msg_fmt = "An unknown exception occurred"
    code = 403

    def __init__(self, message=None, **kwargs):
        self.kwargs = kwargs
        self.kwargs.setdefault("code", self.code)
        try:
            self.message = message or self.msg_fmt % kwargs
        except KeyError:
            # kwargs doesn't match a variable in the message
            # log the issue and the kwargs
            LOG.exception("Exception in string format operation")
            for name, value in self.kwargs.items():
                LOG.error("%(name)s: %(value)s", {"name": name, "value": value})
            self.message = self.msg_fmt
        super().__init__(self.message)


class BillingError(EnforcementException):
    msg_fmt = "Not authorized"


class LeasePastExpirationError(EnforcementException):
    msg_fmt = "Cannot create a lease beyond Chameleon project expiration date. Please ask your PI to request an allocation renewal. https://chameleoncloud.readthedocs.io/en/latest/user/project.html#recharge-or-extend-your-allocation"


class MaxLeaseDurationError(EnforcementException):
    msg_fmt = (
        "Lease duration of %(lease_duration)s seconds must be less "
        "than or equal to the maximum lease duration of %(max_duration)s seconds"
    )


class MaxLeaseUpdateWindowException(EnforcementException):
    msg_fmt = (
        "Lease can only be extended within %(extension_window)s "
        "seconds of the leases current end time."
    )


class MaxPendingSUsError(EnforcementException):
    msg_fmt = (
        "Project %(project)s has %(current).2f SUs in pending leases, and this "
        "would add %(added).2f, more than its limit of %(limit)s. Shorten or "
        "delete pending leases, or ask for a higher limit at "
        "https://chameleoncloud.org/user/help/"
    )


class MaxActiveSUsError(EnforcementException):
    msg_fmt = (
        "Project %(project)s has %(current).2f SUs left in active leases, and "
        "this would add %(added).2f, more than its limit of %(limit)s. Shorten "
        "or end active leases, or ask for a higher limit at "
        "https://chameleoncloud.org/user/help/"
    )


class ResourceGroupNotAllocatedError(EnforcementException):
    msg_fmt = "Project %(project)s's allocation does not include %(group)s nodes."
