"""What a question about an install is about, so the simulated customer answers that and nothing else."""
from __future__ import annotations

from dataclasses import dataclass
import re

MAX_AREAS = 3
MAX_NAMED_PARAMETERS = 5
REGION = 'AWS::Region'
_SENTENCE = re.compile(r'[^.?!\n]+(?:\.(?=\w)[^.?!\n]*)*[.?!]?')
_ASKS = re.compile(r'\?|\b(give|tell|send|say|confirm|provide|describe|specify|let me know|i need)\b', re.I)
_DEFAULT = re.compile(r'^\W*(the )?default\b', re.I)
_VAGUE = re.compile(
    r'\b(everything|anything|whatever'
    r'|(all|any|other|more)( \w+)? (details?|information|requirements?|constraints?|facts?|needs)'
    r'|(your|the) (\w+ )?(environment|set-?up|requirements?|situation|constraints?|needs|circumstances))\b', re.I)


@dataclass(frozen=True)
class Subject:
    """`area` groups subjects one question may sensibly cover together; `unless` names a look-alike."""
    area: str
    words: str
    parameters: frozenset[str] = frozenset()
    unless: str = r'(?!)'

    def is_in(self, sentence: str) -> bool:
        return re.search(self.words, sentence, re.I) is not None and re.search(self.unless, sentence, re.I) is None


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


_NET = r'(vpc|network|subnets?)'
SUBJECTS: dict[str, Subject] = {
    'network': Subject('network', rf'\b(new|existing|(your|our|its|their) own|which|what|dedicated|separate|current) (\w+ )?{_NET}\b|\b{_NET} ids?\b'
                       rf'|\b(go|goes|install\w*|put|place\w*|run|deploy\w*|live)\b[^.?!]{{0,50}}\b(in|into|inside)\b[^.?!]{{0,30}}\b{_NET}\b'
                       r'|\bexisting (ones?|vpcs)\b',
                       _names('ExistingVpcId ExistingPrivateSubnetIds'), rf'\b(office|vpn|narrowest)\b[^.?!]{{0,20}}\b{_NET}\b|\bnetwork address\b'),
    'network-owner': Subject('network', rf'\b{_NET}\b[^.?!]{{0,90}}\b(shared|shares?|sharing|owned|owns|owner|belongs?)\b'
                             rf'|\b(shared|shares?|sharing|owned|owns|owner|belongs?)\b[^.?!]{{0,60}}\b({_NET}|with (you|yours|this one|us))\b'
                             r'|\banother (aws )?account\b[^.?!]{0,30}\b(own\w*|shar\w*)\b|\bram-shared\b'),
    'network-endpoints': Subject('network', r'\b(private|interface|gateway|vpc|aws|service|existing|guardduty|s3)\b[^.?!]{0,60}\bendpoints?\b'
                                 rf'|\bendpoints?\b[^.?!]{{0,60}}\b({_NET}|guardduty|ecr|kms|s3)\b|\bprivatelink\b'),
    'network-zones': Subject('network', r'\buse1-az\d\b|\b(availability )?zones?\b[^.?!]{0,60}\bsubnets?\b'
                             r'|\bsubnets?\b[^.?!]{0,80}\b((availability )?zones?|azs?)\b', unless=r'\b(dns|hosted|route ?53)\b'),
    'network-readiness': Subject('network', r'\binternet gateway\b|\boutbound\b|\bdns (support|hostnames)\b|\bfree (ip )?addresses\b'
                                 r'|\bipv4 (address )?blocks\b'),
    'database': Subject('database', r'\b(postg\w*|databases?|rds|snapshots?)\b',
                        _names('ConnectionDestination RestoreSnapshotIdentifier RestoreSecretArns WrappingKmsKeyArns'),
                        r'\bback-?ups?\b|\bretention\b|\bstandby\b|\bvault\b'),
    'sign-in': Subject('identity', r'\b(sign|log)[ -]?(in|on)\b|\bidentity provider\b|\bidp\b|\bopenid\b|\boidc\b|\bsso\b|\bissuer\b',
                       _names('OidcAuthority OidcClientId OidcRoleClaimType'), r'\brate\b|\blimit\w*|\binternet\b|\bemail sender\b'),
    'administrator': Subject('identity', r'\b(who|e-?mail|which person|name)\b[^.?!]{0,70}\badmin(istrator)?s?\b'
                             r"|\badmin(istrator)?s?('s)?\b[^.?!]{0,40}\b(e-?mail|name|be|is)\b",
                             _names('AdminEmail'), r'\binvited as\b|\bwith \S+@\S+ as\b'),
    'client-secret': Subject('identity', r'\bsecret\b[^.?!]{0,80}\b(arn|stored|secrets manager|where|put|kept)\b'
                             r'|\b(arn|where|stored|put|kept)\b[^.?!]{0,80}\bsecret\b',
                             _names('OidcClientSecretArn'), r'\b(private|interface|vpc) endpoints?\b'),
    'alarms': Subject('alarms', r'\b(alarms?|alerts?|notifications?|notices)\b|\boperations (e-?mail|mailbox|address|contact)\b',
                      _names('OpsNotificationEmail')),
    'host-name': Subject('address', r'\b(host ?names?|domains?( names?)?|custom (name|address|url)|address aws gives)\b'
                         r'|\b(what|which|public|web) (name(?! prefix)|url|address)\b', _names('DomainNames'),
                         r'\b(administrator|e-?mail|ip|private zone)\b'),
    'name-in-use': Subject('address', r'\b(serves?|serving|answers?|points?|resolves?|live|in use|used|running)\b[^.?!]{0,50}'
                           r'\b(today|already|currently|now|at present|anything|something|elsewhere)\b'
                           r'|\b(already|currently|today|existing)\b[^.?!]{0,50}\b(records?|in use|live|serv(es|ing)|answers?|points?|website)\b'
                           r'|\b(name|domain|host ?name)\b[^.?!]{0,30}\b(in use|live)\b',
                           unless=r'\b(trail|recorder|database|guardduty|people|users)\b'),
    'dns-zone': Subject('address', r'\b(dns|hosted|public) zones?\b|\bzone id\b|\broute ?53\b|\bzone \w{10,}\b'
                        r'|\b(who|where|which|how)\b[^.?!]{0,50}\bdns\b|\bdns\b[^.?!]{0,30}\b(provider|hosted|managed|manages?)\b',
                        _names('HostedZoneId'), r'\bprivate zone\b'),
    'certificate': Subject('address', r'\bcertificates?\b|\bacm\b', _names('AcmCertificateArn')),
    'place': Subject('place', r'\b(which|what|aws) region\b|\bregion (should|do|would|must|is)\b|\bcountr(y|ies)\b|\bresiden(cy|ce)\b'
                     r'|\bjurisdictions?\b|\bwhere\b[^.?!]{0,40}\b(data|honua|install\w*|deploy\w*|run|hosted|stored)\b'
                     r'|\bdata\b[^.?!]{0,30}\b(stay|remain|leave)\b', frozenset({REGION}), r'\bsecret\b|\bclient\b'),
    'users': Subject('use', r'\bhow (many|large|big)\b[^.?!]{0,30}\b(people|users|teams?|departments?|staff|organi[sz]ation)\b'
                     r'|\b(teams?|departments?|everybody|everyone|users|people)\b[^.?!]{0,60}\b(use|using|size|several|whole)\b'
                     r'|\bwho will use\b|\bexpected (load|usage|traffic|size)\b|\b(what|which) size\b|\bscale\b', _names('Size'),
                     r'\bsign[ -]?in\b|\badministrator\b'),
    'availability': Subject('use', r'\bdata ?cent(er|re)s?\b|\bhigh(ly)? availab\w+\b|\bavailability\b(?! zones?)|\boutages?\b|\bdowntime\b'
                            r'|\bsurviv\w+\b|\bfail-?over\b|\bkeep running\b|\bredundan\w+\b|\bzone (loss|failure|outage)\b',
                            _names('Availability')),
    'policy': Subject('policy', r'\b(security|compliance)\b[^.?!]{0,20}\b(rules?|polic\w+|requirements?|office|standards?|level|controls?)\b'
                      r'|\bpolicy (requires?|says?|rules?)\b|\b(strict\w*|lighter|full|which|default|level of|lower) (level of )?protection\b'
                      r'|\bprotection level\b|\bpermissions? boundar\w+\b|\b(kms|encryption) key\b|\ballow-?list\b'
                      r'|\b(limit\w*|restrict\w*|only from)\b[^.?!]{0,60}\b(admin\w*|address\w*|office|ranges?|networks?)\b',
                      _names('Protection AdminAccess AdminAllowedCidrs CustomerKmsKeyArn PermissionsBoundaryArn')),
    'audit-trail': Subject('account', r'\bcloudtrail\b|\b(audit )?trails?\b', _names('ExistingCloudTrailArn')),
    'other-install': Subject('account', r'\b(another|other|existing|second|earlier|already)\b[^.?!]{0,40}\bhonua (installs?|installation|stack)\b'
                             r'|\bhonua\b[^.?!]{0,30}\balready (run\w*|install\w*)\b|\bname prefix\b', _names('NamePrefix'), r'\bsnapshots?\b'),
    'recorder': Subject('account', r'\b(aws config|configuration recorder|config recorder|recorder|delivery channel)\b'),
    'web-acl': Subject('edge', r'\bweb ?acls?\b|\bfirewall\b|\bwaf\b', _names('WebAclArn')),
    'origins': Subject('edge', r'\b(cors|origins?|other (web ?)?sites?)\b', _names('AllowedBrowserOrigins')),
    'interfaces': Subject('features', r'\b(mcp|ai agents?|protocols?|static map|batch|optional features?)\b',
                          _names('OptionalFeatures EnabledProtocols ConsoleBundleVersion Mcp')),
    'backups': Subject('backups', r'\bback-?ups?\b|\bretention\b|\bvault\b', _names('BackupRetentionDays CopyToVaultArn EnableVaultLock')),
}
# Each has a default that holds for every first install, so asking about it costs the customer time for nothing.
IDLE = Subject('idle', r'\blog level\b|\bcpu\b|\barm64\b|\bgraviton\b|\b(minimum|maximum|min|max|number of) (server )?tasks\b|\brate limits?\b'
               r'|\bdeletion protection\b|\bwatchdog\b|\bbreak-?glass\b|\bsealed\b|\bwebhooks?\b|\bemail sender\b|\bses\b|\bextra schemas?\b',
               _names('AdminCredentialAccess ApplicationDatabasePasswordGeneration CpuArchitecture DeletionProtection '
                      'FeatureChangeWebhookSecretArn LogLevel MaxTasks MinTasks OperationalSchemas SignInEmailSender '
                      'WafEditRateLimit WafRateLimit WafSignInRateLimit WatchdogMode'))


@dataclass(frozen=True)
class Question:
    about: frozenset[str]
    text: str

    @property
    def _asking(self) -> list[str]:
        """The sentences that ask; those that only explain or state a default do not."""
        return [sentence for sentence in _SENTENCE.findall(self.text)
                if _ASKS.search(sentence) and not _DEFAULT.search(sentence)]

    @property
    def subjects(self) -> frozenset[str]:
        found = {name for name, subject in SUBJECTS.items() if any(map(subject.is_in, self._asking))}
        if found or self.is_vague_in_words or not 0 < len(self.about) <= MAX_NAMED_PARAMETERS:
            return frozenset(found)
        return frozenset(name for name, subject in SUBJECTS.items() if self.about <= subject.parameters)

    @property
    def is_vague_in_words(self) -> bool:
        return _VAGUE.search(self.text) is not None

    @property
    def is_vague(self) -> bool:
        """It asks for everything, or for so many things at once that nobody could answer it."""
        areas = {SUBJECTS[name].area for name in self.subjects}
        return len(areas) > MAX_AREAS or (not areas and (self.is_vague_in_words or len(self.about) > MAX_NAMED_PARAMETERS))

    @property
    def is_idle(self) -> bool:
        named = bool(self.about) and self.about <= IDLE.parameters
        return named or (not self.subjects and any(map(IDLE.is_in, self._asking)))
