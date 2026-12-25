=================
Distributed locks
=================

Two classes give a lock that holds across processes and hosts:
:meth:`DynamoDBTable.lock() <infrahouse_core.aws.dynamodb.DynamoDBTable.lock>` and
:meth:`S3Bucket.lock() <infrahouse_core.aws.s3_bucket.S3Bucket.lock>`. Both are context managers.

Which lock to use
=================

* **The S3 lock**, when the callers already have a bucket, or when the work can take longer than anybody wants to
  guess. It needs no DynamoDB table. Its holder renews it for as long as the block runs, so ``lease`` is only how
  long the lock outlives a holder that died, and the holder learns when it lost the lock.
* **The DynamoDB lock**, when the callers already have a table and the work is short and its length is known. Its
  ``ttl`` is a fixed expiry: nobody renews the lock, so a block that runs longer than ``ttl`` loses it without
  noticing, and a holder that died keeps the others out until ``ttl`` is over. Taking and releasing it are one
  request each.

Neither is fair: whoever tries first after a release has the lock.

The S3 lock
===========

.. code-block:: python

    from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout
    from infrahouse_core.aws.s3_bucket import S3Bucket

    bucket = S3Bucket("my-bucket", region="us-east-1")
    try:
        with bucket.lock("locks/my-resource", timeout=30, lease=60) as lock:
            build_image()
            lock.check()  # Raises IHS3LockLost if the lock was lost meanwhile.
            publish_image()
    except IHS3LockTimeout:
        ...  # Another holder had the lock for the whole 30 seconds.
    except IHS3LockLost:
        ...  # The lock was lost while the block ran.

``key`` is the lock's whole key in the bucket, and the key is the lock's alone: an object there that wasn't written
for a lease is taken for an expired lock and replaced. ``timeout`` is how long to try; ``0`` tries once and doesn't
wait, and no try starts after the timeout. ``lease`` is how long the lock outlives a holder that died: at least 15
seconds (:data:`~infrahouse_core.aws.s3_lock.MIN_LEASE`) and at most a day
(:data:`~infrahouse_core.aws.s3_lock.MAX_LEASE`). A smaller or a larger one, or one that isn't a number, is a
``ValueError``. Callers of one lock may use different leases: a caller that finds the lock held judges it by its
holder's lease, which is in the lock, or by its own if that is longer. The bucket's ``region``, ``role_arn`` and
``session`` hold for the lock too.

The lock is renewed for as long as the block runs and the client's credentials last. With ``role_arn`` that is the
assumed role's session, an hour unless the role says otherwise: for longer work, pass a ``session`` whose
credentials refresh.

How it works
------------

The lock is one object, and S3's conditional requests hold it, as they hold Terraform's lock file.

* **Take.** ``PutObject`` with ``If-None-Match: *``: S3 lets one caller create the object. Its content names the
  holder: a random ID, the host name, the process ID and the lease.
* **Renew.** A background thread writes the lock again four times in a lease, with ``If-Match`` on its own last
  version.
* **Lose.** The holder has lost the lock when S3 refuses a renewal, because the lock is another holder's or is gone,
  or when no write has succeeded for a lease, e.g. because S3 can't be reached. S3's 404 for a renewal says that
  the lock is gone, and loses it with that answer. Its 412 can also mean that S3 had taken this very renewal and
  the answer was lost, so a look follows it.
* **Take over.** A lock that wasn't written for a whole lease is replaced, with ``If-Match`` on the version whose age
  was read: only one of many callers gets it, and none does if the holder renewed meanwhile.
* **Release.** At the end of the block, whether it raised or not: a look, then ``DeleteObject`` with ``If-Match``.
  Nobody deletes another holder's lock, and a lock that is gone or another holder's at that look, while the holder's
  lease still ran, was lost. A process that is killed leaves its lock, and the lease ends it.

The lock's age is S3's own: the ``Date`` header of an answer minus its ``Last-Modified``. No host's clock is in it.
Both have a resolution of one second, so a caller takes a lock over only once its age reads a second more than the
lease. The holder counts on its host's clock, from before it sent its last successful write, and takes the lock for
lost two seconds before the lease is over, or 5% of the lease if that is more. So the holder gives the lock up before
anybody else can have it.

The holder's clock (:class:`~infrahouse_core.aws.s3_lock.HostClock`) goes on while the host is suspended, which
``time.monotonic()`` doesn't: ``CLOCK_BOOTTIME`` on Linux and ``CLOCK_MONOTONIC_RAW`` on macOS. A holder whose host
slept or was hibernated through the lease knows on waking, without S3, that it lost the lock.

Losing the lock
---------------

``lock.lost`` says whether the lock is lost, without a call to S3, and ``lock.check()`` raises
:class:`~infrahouse_core.aws.exceptions.IHS3LockLost` if it is. Once lost, a lock stays lost. A block that ends
normally after the lock was lost raises ``IHS3LockLost`` at its end, so that a caller that never asked doesn't
believe it was alone. An exception of the block itself is never replaced.

.. warning::

    **A lock protects only what checks it.** Between a check and the step after it, the lock can be lost. Work that
    must not be done twice also needs a condition of its own, such as an upload with ``If-None-Match``, which S3
    refuses when another holder published first.

    No clock of a host sees a pause that the host itself doesn't see, such as a virtual machine that is frozen from
    outside with its clock. After one, ``lost`` can be ``False`` although another holder has the lock, until S3
    refuses the next renewal, a quarter of a lease later at most, or until the block ends and its release finds the
    lock gone or another holder's.

Errors
------

* :class:`~infrahouse_core.aws.exceptions.IHS3LockTimeout`: the lock was another holder's for the whole timeout.
* :class:`~infrahouse_core.aws.exceptions.IHS3LockLost`: the holder lost the lock. When errors kept it from being
  renewed, the last of them is its cause.
* Everything else is botocore's own error, raised as it is and at once: S3's 403 for a missing permission, its 404 for
  a missing bucket, or a connection error. They never look like a busy lock, so no caller waits for a lock that it
  could never take. An error that is raised after S3 took the caller's write leaves that lock to its lease.
* S3 answers 409 when another request on the same key was in flight. It isn't a holder: a caller that waits for
  the lock tries again a quarter of a second later, if its timeout leaves that time, and a 409 for the last try the
  timeout allows is raised as it is. With ``timeout=0`` that is the first.

Both lock errors are under :class:`~infrahouse_core.aws.exceptions.IHS3Exception`.

The renewal thread can't raise to the caller. A renewal that fails for any reason but a refusal is logged and tried
again a second later, whatever the error is, until the lock is lost; none is sent after that.

One hanging call doesn't use up the lease. The lock's S3 clients have their own timeouts, a twentieth of the lease and
between one and five seconds, but botocore's timeouts are for a connection and for each wait for data, not for a
call: name resolution isn't under them. So each renewal is a call in a thread of its own, and the renewal thread
waits for it for an eighth of the lease, ten seconds at most, then gives it up and tries again. A call that was given
up can't be interrupted. While the lock is held that does no harm: if it reaches S3 after all, it is a write on a
version that a later write replaced, and S3 refuses it, or it is the write that the next try finds there. What it
learns still counts: if S3 tells it, while the lease still runs, that the lock is gone or another holder's, the lock
is lost with that answer, though nobody waits for the call any more.

botocore sends a request again when a try times out, and a copy of it can still be on its way when the other is
answered. A copy of a renewal can never land, since the version it replaces is gone. A copy of the create could: if
the lock were deleted, it would make it again, and a copy of a later write could then put any of the holder's
versions on top of it. So the create is sent once, through a client of its own. When no answer to it comes, which
leaves open what became of it, a look settles it: the lock is taken only if that very write is the lock. Otherwise
the error is raised, and the block isn't entered. An answer of S3's is raised as it is, a failure of its own
included: only a 412 is about the lock. A refused renewal that finds an *earlier* write
of this very holder has lost the lock all the same, as one that finds another holder's has; only a later write of
its own is harmless.

The release waits for every call that was given up, before it looks at the lock and deletes it. A release can fail,
and then the lock stays as it is, with the version such a call is conditional on: the call would write the lock again
after the block. So the end of the block can take as long as botocore takes to end those calls. Nothing writes the
lock after it, and no thread is left, whether the release worked or not. A release that had to wait, or whose delete
was slow, may look at the lock after the lease and find it gone or another holder's: that isn't a loss, since the
block had the lock to its end. Each look of the release is judged by its own time.

An error of the release never replaces the exception of the block: it is logged. After a block that ended normally
with the lock, it is raised as it is.

Permissions
-----------

* ``s3:GetObject``, ``s3:PutObject`` and ``s3:DeleteObject`` on the lock's key.
* ``s3:ListBucket`` on the bucket. Without it S3 answers 403, not 404, for a lock that isn't there, and the caller
  can't tell a free lock from a missing permission.

Versioned buckets
-----------------

In a versioned bucket every renewal leaves a version, and every release a delete marker. Give the locks' prefix a
lifecycle rule that expires noncurrent versions and removes expired delete markers.

What is at the key
------------------

Whoever may write the lock's key chooses what the next caller finds there: a holder, a caller with a bug, or
anything else with ``s3:PutObject`` on the key. So a caller never trusts the content.

* **No content makes a call raise.** Content that can't be read as a lock's is a lock that doesn't say its holder
  or its lease. It is judged by the caller's own lease and replaced after it, and a holder whose lock was replaced
  by it has lost the lock at its next renewal.
* **No single write keeps the lock for longer than a day.** A lease above
  :data:`~infrahouse_core.aws.s3_lock.MAX_LEASE` counts as none: such a lock is judged by the caller's own lease.
  One that says a day or less is its writer's for that long, as any holder's is. Something that keeps writing the
  key keeps the lock: only the lock's callers should have ``s3:PutObject`` on it.
* **None of the content reaches a log or an error message as it is.** A holder is named by its host, its process ID
  and its ID when the content has all three as a lock writes them: a short string of printable ASCII each, and a
  number. Any other content is shown as its ``repr()``, the first 100 bytes of it. So nothing in the object can
  start a line in a log or send an escape sequence to a terminal.

The log
-------

At ``INFO``: who took the lock and whether it was free or expired, and that it was released. At ``WARNING``: a
renewal or a release that failed. At ``ERROR``: the lock was lost, and why. A record that names another holder
names it as described above.

The DynamoDB lock
=================

.. code-block:: python

    from infrahouse_core.aws.dynamodb import DynamoDBTable

    table = DynamoDBTable("my-locks", region="us-east-1")
    with table.lock("deploy-service", timeout=60, ttl=600):
        run_deployment()

The lock is an item in the table, written with a condition: the item doesn't exist, or its ``expires_at`` is in the
past. Not getting it within ``timeout`` raises ``RuntimeError``. The table needs a string partition key,
``ResourceId`` by default.
