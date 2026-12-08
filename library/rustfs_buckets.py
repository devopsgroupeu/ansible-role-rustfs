#!/usr/bin/python
# -*- coding: utf-8 -*-
# Copyright: (c) 2026, DevOpsGroup
# Apache License 2.0 (see LICENSE)

"""Role-internal module of devopsgroupeu.rustfs: buckets and bucket users."""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

DOCUMENTATION = r"""
---
module: rustfs_buckets
short_description: Create RustFS buckets and one IAM user per bucket consumer
description:
  - Creates every bucket that is missing, over the S3 API.
  - For every user, creates or updates a canned policy C(<bucket>-readwrite)
    that allows listing its bucket and reading, writing and deleting the
    objects in it (multipart uploads included) and nothing else, so no
    bucket policy, versioning, lifecycle or object lock change and no
    bucket deletion. It creates the IAM user, or resets its secret and
    enables it when the secret no longer authenticates or the user is
    disabled, and makes that policy the only one attached to the user
    (RustFS admin API).
  - Never deletes a bucket, a user or a policy.
  - Uses the native admin API path C(/rustfs/admin/v3), which takes plain
    JSON bodies, signed with AWS Signature Version 4 like S3 requests.
  - Python standard library only; never uses a proxy from the environment.
options:
  url:
    description: Base URL of one RustFS node, for example C(https://rustfs1:9000).
    type: str
    required: true
  ca_path:
    description: CA file that must sign the node certificate. Empty uses the OS store.
    type: str
    default: ""
  access_key:
    description: Root access key.
    type: str
    required: true
  secret_key:
    description: Root secret key.
    type: str
    required: true
  buckets:
    description: Bucket names.
    type: list
    elements: str
    default: []
  users:
    description: One IAM user per consumer.
    type: list
    elements: dict
    default: []
    suboptions:
      access_key:
        description: User name (access key).
        type: str
        required: true
      secret_key:
        description: User secret key.
        type: str
        required: true
      bucket:
        description: The only bucket the user may read and write.
        type: str
        required: true
"""

RETURN = r"""
buckets:
  description: Buckets created (or that would be created in check mode).
  type: list
  elements: str
  returned: always
users:
  description: Users created or changed (or that would be in check mode).
  type: list
  elements: str
  returned: always
"""

import datetime
import hashlib
import hmac
import http.client
import json
import re
import ssl
import urllib.parse

from ansible.module_utils.basic import AnsibleModule

REGION = "us-east-1"
SERVICE = "s3"
ADMIN = "/rustfs/admin/v3"
# Errors of a signed request whose credentials do not authenticate.
AUTH_ERRORS = ("InvalidAccessKeyId", "SignatureDoesNotMatch")


class RustfsError(Exception):
    pass


class Client(object):
    """One SigV4 signer and connection settings for a node."""

    def __init__(self, url, ca_path):
        self.url = urllib.parse.urlsplit(url.rstrip("/"))
        self.context = None
        if self.url.scheme == "https":
            try:
                self.context = ssl.create_default_context(cafile=ca_path or None)
            except OSError as exc:
                raise RustfsError("Loading the CA %s: %s" % (ca_path or "of the OS store", exc))

    def request(self, creds, method, path, query=None, body=b""):
        """Send one signed request; return (status, body bytes)."""
        query = sorted((query or {}).items())
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        day = now.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(body).hexdigest()
        path = urllib.parse.quote(path, safe="/~")
        canonical_query = "&".join(
            "%s=%s" % (urllib.parse.quote(k, safe="~"), urllib.parse.quote(v, safe="~")) for k, v in query
        )
        host = self.url.netloc
        canonical_request = "\n".join([
            method,
            path,
            canonical_query,
            "host:%s\nx-amz-content-sha256:%s\nx-amz-date:%s\n" % (host, payload_hash, amz_date),
            "host;x-amz-content-sha256;x-amz-date",
            payload_hash,
        ])
        scope = "%s/%s/%s/aws4_request" % (day, REGION, SERVICE)
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ])
        key = ("AWS4" + creds["secret_key"]).encode("utf-8")
        for part in (day, REGION, SERVICE, "aws4_request"):
            key = hmac.new(key, part.encode("utf-8"), hashlib.sha256).digest()
        signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        headers = {
            "Host": host,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=host;x-amz-content-sha256;x-amz-date, "
            "Signature=%s" % (creds["access_key"], scope, signature),
        }
        if self.context is not None:
            conn = http.client.HTTPSConnection(self.url.hostname, self.url.port, context=self.context, timeout=30)
        else:
            conn = http.client.HTTPConnection(self.url.hostname, self.url.port, timeout=30)
        try:
            conn.request(method, path + ("?" + canonical_query if canonical_query else ""), body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise RustfsError("%s %s: %s" % (method, path, exc))
        finally:
            conn.close()


def error_code(body):
    """The <Code> of an S3 error body, or ""."""
    match = re.search(rb"<Code>([^<]*)</Code>", body or b"")
    return match.group(1).decode("utf-8", "replace") if match else ""


def expect(status, body, wanted, what):
    if status not in wanted:
        raise RustfsError(
            "%s answered HTTP %d %s" % (what, status, error_code(body) or body[:200].decode("utf-8", "replace"))
        )


# What the consumers (etcd snapshots, Longhorn, Loki, Velero) need: list
# the bucket, read, write and delete objects, multipart uploads. Not s3:*,
# which would also let a leaked key change the bucket policy, versioning,
# lifecycle or object lock, or delete the bucket.
BUCKET_ACTIONS = ["s3:GetBucketLocation", "s3:ListBucket", "s3:ListBucketMultipartUploads"]
OBJECT_ACTIONS = [
    "s3:AbortMultipartUpload",
    "s3:DeleteObject",
    "s3:GetObject",
    "s3:ListMultipartUploadParts",
    "s3:PutObject",
]


def bucket_policy(bucket):
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": BUCKET_ACTIONS,
                "Resource": ["arn:aws:s3:::%s" % bucket],
            },
            {
                "Effect": "Allow",
                "Action": OBJECT_ACTIONS,
                "Resource": ["arn:aws:s3:::%s/*" % bucket],
            },
        ],
    }


def normalize(policy):
    """Compare policies by meaning: one value or a list, in any order."""

    def as_set(value):
        return sorted(set([value] if isinstance(value, str) else (value or [])))

    statements = []
    for st in policy.get("Statement") or []:
        statements.append(json.dumps(
            dict((k, as_set(v) if k in ("Action", "NotAction", "Resource", "NotResource") else v)
                 for k, v in st.items() if v not in (None, "", [], {})),
            sort_keys=True,
        ))
    return sorted(statements)


def ensure_bucket(client, root, bucket, check_mode):
    status, body = client.request(root, "HEAD", "/" + bucket)
    if status == 200:
        return False
    expect(status, body, (404,), "HEAD of bucket %s" % bucket)
    if not check_mode:
        status, body = client.request(root, "PUT", "/" + bucket)
        expect(status, body, (200,), "Creating bucket %s" % bucket)
    return True


def ensure_policy(client, root, name, document, check_mode):
    status, body = client.request(root, "GET", ADMIN + "/info-canned-policy", {"name": name})
    if status == 200:
        # RustFS 1.0.6 answers {"policy_name": ..., "policy": {...}};
        # PolicyDoc serializes the same document as "Policy".
        doc = json.loads(body.decode("utf-8"))
        current = doc.get("policy") or doc.get("Policy") or {}
        if normalize(current) == normalize(document):
            return False
    else:
        expect(status, body, (404,), "Reading policy %s" % name)
    if not check_mode:
        status, body = client.request(
            root, "PUT", ADMIN + "/add-canned-policy", {"name": name}, json.dumps(document).encode("utf-8")
        )
        expect(status, body, (200,), "Writing policy %s" % name)
    return True


def ensure_user(client, root, user, policy, check_mode):
    """Create the user or reset its secret, then attach only its policy."""
    ak = user["access_key"]
    status, body = client.request(root, "GET", ADMIN + "/user-info", {"accessKey": ak})
    info = {}
    if status == 200:
        info = json.loads(body.decode("utf-8"))
    else:
        expect(status, body, (404,), "Reading user %s" % ak)

    changed = False
    secret_ok = False
    # A disabled user (rc admin user disable) is written again with status
    # enabled: rustfs_users is the desired state. To revoke a key, rotate
    # secret_key or remove the user from rustfs_users and delete it by hand.
    if info and info.get("status") == "enabled":
        # The secret is never returned: it is current when it authenticates.
        # A 403 for a missing permission still proves the secret.
        status, body = client.request(user, "GET", "/")
        expect(status, body, (200, 403), "Signing in as user %s" % ak)
        secret_ok = not (status == 403 and error_code(body) in AUTH_ERRORS)
    if not secret_ok:
        changed = True
        if not check_mode:
            payload = json.dumps({"secretKey": user["secret_key"], "status": "enabled"}).encode("utf-8")
            status, body = client.request(root, "PUT", ADMIN + "/add-user", {"accessKey": ak}, payload)
            expect(status, body, (200,), "Writing user %s" % ak)

    if info.get("policyName") != policy:
        changed = True
        if not check_mode:
            status, body = client.request(
                root, "PUT", ADMIN + "/set-user-or-group-policy",
                {"policyName": policy, "userOrGroup": ak, "isGroup": "false"},
            )
            expect(status, body, (200,), "Attaching policy %s to user %s" % (policy, ak))
    return changed


def main():
    module = AnsibleModule(
        argument_spec=dict(
            url=dict(type="str", required=True),
            ca_path=dict(type="str", default=""),
            access_key=dict(type="str", required=True, no_log=True),
            secret_key=dict(type="str", required=True, no_log=True),
            buckets=dict(type="list", elements="str", default=[]),
            users=dict(
                type="list",
                elements="dict",
                default=[],
                options=dict(
                    access_key=dict(type="str", required=True),
                    secret_key=dict(type="str", required=True, no_log=True),
                    bucket=dict(type="str", required=True),
                ),
            ),
        ),
        supports_check_mode=True,
    )
    params = module.params
    root = {"access_key": params["access_key"], "secret_key": params["secret_key"]}
    created, changed_users = [], []
    try:
        client = Client(params["url"], params["ca_path"])
        for bucket in params["buckets"]:
            if ensure_bucket(client, root, bucket, module.check_mode):
                created.append(bucket)
        for user in params["users"]:
            policy = "%s-readwrite" % user["bucket"]
            policy_changed = ensure_policy(client, root, policy, bucket_policy(user["bucket"]), module.check_mode)
            if ensure_user(client, root, user, policy, module.check_mode) or policy_changed:
                changed_users.append(user["access_key"])
    except (RustfsError, ValueError) as exc:
        module.fail_json(msg=str(exc), buckets=created, users=changed_users)
    module.exit_json(changed=bool(created or changed_users), buckets=created, users=changed_users)


if __name__ == "__main__":
    main()
