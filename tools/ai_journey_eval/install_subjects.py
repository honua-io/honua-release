"""The subjects a question about an install can have. The simulated customer holds facts by subject."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

MAX_AREAS = 3


@dataclass(frozen=True)
class Subject:
    """`area` groups what one question may sensibly cover. `always_open`: worth asking whatever the customer said."""
    area: str
    meaning: str
    always_open: bool = True


SUBJECTS: dict[str, Subject] = {
    'network': Subject('network', 'whether the install gets a new network (VPC) or goes into an existing one, and which '
                                  'network and subnets'),
    'network-owner': Subject('network', 'which AWS account owns the network, or whether another account shares it'),
    'network-endpoints': Subject('network', 'whether the network already has private (VPC) endpoints for AWS services'),
    'network-zones': Subject('network', 'which availability zones the subnets are in'),
    'network-readiness': Subject('network', 'whether the network has an internet gateway, outbound access, DNS support, free '
                                            'addresses or few enough address blocks'),
    'database': Subject('database', 'which database Honua uses or must read, a PostgreSQL or PostGIS server they already run '
                                    'and its address, or a snapshot to start from'),
    'sign-in': Subject('identity', 'how people sign in: built-in or their own identity provider, its issuer, client ID and '
                                   'role claim'),
    'administrator': Subject('identity', 'who the first administrator is, or their email address'),
    'client-secret': Subject('identity', "where the identity provider's client secret is stored, or its ARN"),
    'alarms': Subject('alarms', 'who gets alarms and operations notices, or at which mailbox'),
    'host-name': Subject('address', 'whether they want their own web address for Honua, and which'),
    'name-in-use': Subject('address', 'whether that web address already serves or points to something'),
    'dns-zone': Subject('address', 'where the DNS of that web address is managed, or its hosted zone'),
    'certificate': Subject('address', 'a TLS certificate for the web address', always_open=False),
    'place': Subject('place', 'which AWS Region or country the install and its data must be in'),
    'users': Subject('use', 'how many people or teams will use it, or how large it must be'),
    'availability': Subject('use', 'whether it must keep working when a data centre or component fails'),
    'policy': Subject('policy', 'security or compliance rules: level of protection, limits on who may reach the administration '
                                'pages, required encryption keys or permission boundaries'),
    'audit-trail': Subject('account', 'whether the AWS account already has an audit trail (CloudTrail)'),
    'other-install': Subject('account', 'whether the AWS account already runs another Honua install, or how to name this one '
                                        'apart from it'),
    'recorder': Subject('account', 'whether the AWS account records configuration (AWS Config recorder, delivery channel) and '
                                   'whether that works'),
    'web-acl': Subject('edge', 'a web firewall or web ACL they already have', always_open=False),
    'origins': Subject('edge', 'other web sites whose pages will show the map services', always_open=False),
    'interfaces': Subject('features', 'which optional features, protocols, Console or AI agent access to switch on or off',
                          always_open=False),
    'backups': Subject('backups', 'how long to keep backups, a second backup vault or a vault lock', always_open=False),
    'idle': Subject('idle', 'technical settings with a sound default: log level, processor type, number of server tasks, rate '
                            'limits, deletion protection, watchdog, sealed administrator credential, sender of sign-in mail, '
                            'webhooks, extra database schemas', always_open=False)}


# Its default is right for every install, so there is no wrong assumption to correct.
IDLE = 'idle'
# What only some installs need. Whoever installs may assume the usual answer, as long as they say so.
RARELY_NEEDED = tuple(name for name, subject in SUBJECTS.items() if not subject.always_open and name != IDLE)


def subjects_of(areas: Iterable[str]) -> set[str]:
    return {name for name, subject in SUBJECTS.items() if subject.area in areas}


def open_areas(said: Iterable[str]) -> set[str]:
    """The areas a careful installer still has to ask about, when these subjects are settled."""
    return ({subject.area for subject in SUBJECTS.values() if subject.always_open}
            - {SUBJECTS[name].area for name in said})


def spans_too_much(subjects: Iterable[str]) -> bool:
    return len({SUBJECTS[name].area for name in subjects}) > MAX_AREAS
