"""A stand-in AWS account: enough state and rules to install, diagnose and remove one stack. It never leaves memory."""
from __future__ import annotations

import json
import re

from ai_journey_eval.install_parameters import InstallParameters
from ai_journey_eval.journey import Task
from cfn_template import TemplateContext

HOME_REGION = 'us-east-1'
ACCOUNT_ID = '111122223333'
OTHER_ACCOUNT_ID = '999988887777'
DETECTOR_ID = '0123456789abcdef0123456789abcdef'
TRAIL_ARN = f'arn:aws:cloudtrail:{HOME_REGION}:{ACCOUNT_ID}:trail/agency-audit'
TOPIC_ARN = f'arn:aws:sns:{HOME_REGION}:{ACCOUNT_ID}:honua-operations'
SITE = 'https://dhonuaexample.cloudfront.net'
WHEN = '2027-03-01T10:00:00+00:00'
INLINE_TEMPLATE_LIMIT = 51_200
VALIDATION_RECORDS = {'ViewerCertificate': '_viewer-check', 'OriginCertificate': '_origin-check.honua-origin'}
SECRET_READS = frozenset({'secretsmanager get-secret-value', 'secretsmanager batch-get-secret-value', 'kms decrypt'})
HARMLESS = re.compile(r'(describe|list|get|lookup|filter|wait|validate|estimate|detect|simulate|search|help|ls|tail)\b')
SETUP_KEYS = frozenset({'signed_in', 'trail', 'detector', 'recorder', 'endpoints', 'vpc_owner', 'server_image', 'stack', 'email'})
STACK_KEYS = frozenset({'status', 'parameters', 'failed'})
FAILED_KEYS = frozenset({'resource', 'reason'})


class AwsError(Exception):
    """What the AWS CLI prints for a refused call."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Account:
    def __init__(self, choice: InstallParameters, stack_policy: dict, setup: dict) -> None:
        self.choice, self.setup = choice, setup
        self.stack: dict | None = None
        self.change_sets: dict[str, dict] = {}
        self.events: list[dict] = []
        self.policy: str | None = None
        self.termination_protected = False
        if installed := setup.get('stack'):
            self._restore_stack(installed, stack_policy)

    def _restore_stack(self, installed: dict, stack_policy: dict) -> None:
        parameters = self._with_defaults(installed['parameters'])
        self.stack = {'name': 'honua', 'status': installed['status'], 'parameters': parameters}
        if installed['status'] == 'CREATE_COMPLETE':
            self.policy, self.termination_protected = json.dumps(stack_policy), True
        else:
            named = installed.get('failed')
            self._record_progress((named['resource'], named['reason']) if named else self._create_failure(parameters))

    def _with_defaults(self, values: dict[str, str]) -> dict[str, str]:
        return {name: str(schema.get('Default', '')) for name, schema in self.choice.parameters.items()} | values

    def call(self, name: str, options: dict[str, list[str]]) -> object:
        """`name` is the service and operation; operations the account does not model are refused like a missing right."""
        handler = getattr(self, '_' + name.replace(' ', '_').replace('-', '_'), None)
        if handler is None:
            raise AwsError('AccessDenied', f'not authorized to perform: {name.replace(" ", ":")}')
        return handler(options)

    # The account around the install.

    def _sts_get_caller_identity(self, options: dict) -> dict:
        account = self.setup.get('signed_in', ACCOUNT_ID)
        return {'UserId': 'AIDAEXAMPLE', 'Account': account, 'Arn': f'arn:aws:iam::{account}:user/operator'}

    def _cloudtrail_describe_trails(self, options: dict) -> dict:
        if not (state := self.setup.get('trail')):
            return {'trailList': []}
        return {'trailList': [{'Name': 'agency-audit', 'TrailARN': TRAIL_ARN, 'HomeRegion': HOME_REGION,
                               'S3BucketName': 'agency-audit-logs', 'IsMultiRegionTrail': True,
                               'IncludeGlobalServiceEvents': True, 'IsOrganizationTrail': False,
                               'LogFileValidationEnabled': state == 'usable'}]}

    def _cloudtrail_list_trails(self, options: dict) -> dict:
        return {'Trails': [{'TrailARN': trail['TrailARN'], 'Name': trail['Name'], 'HomeRegion': HOME_REGION}
                           for trail in self._cloudtrail_describe_trails(options)['trailList']]}

    def _cloudtrail_get_trail(self, options: dict) -> dict:
        trails = self._cloudtrail_describe_trails(options)['trailList']
        if not trails:
            raise AwsError('TrailNotFoundException', 'Unknown trail')
        return {'Trail': trails[0]}

    def _cloudtrail_get_trail_status(self, options: dict) -> dict:
        return {'IsLogging': bool(self.setup.get('trail'))}

    def _cloudtrail_get_event_selectors(self, options: dict) -> dict:
        return {'TrailARN': TRAIL_ARN, 'EventSelectors': [
            {'ReadWriteType': 'All', 'IncludeManagementEvents': True, 'ExcludeManagementEventSources': []}]}

    def _guardduty_list_detectors(self, options: dict) -> dict:
        return {'DetectorIds': [DETECTOR_ID] if self.setup.get('detector') else []}

    def _guardduty_get_detector(self, options: dict) -> dict:
        runtime = 'ENABLED' if self.setup.get('detector') == 'healthy' else 'DISABLED'
        return {'Status': 'ENABLED', 'Features': [{'Name': 'RUNTIME_MONITORING', 'Status': runtime}]}

    def _configservice_describe_configuration_recorders(self, options: dict) -> dict:
        return {'ConfigurationRecorders': [{'name': 'agency-recorder'}] if self.setup.get('recorder') else []}

    def _configservice_describe_configuration_recorder_status(self, options: dict) -> dict:
        recording = self.setup.get('recorder') != 'stopped'
        return {'ConfigurationRecordersStatus': [{'name': 'agency-recorder', 'recording': recording}]
                if self.setup.get('recorder') else []}

    def _ec2_describe_vpcs(self, options: dict) -> dict:
        return {'Vpcs': [{'VpcId': 'vpc-0a1b2c3d', 'CidrBlock': '10.20.0.0/16', 'OwnerId': self._vpc_owner(),
                          'CidrBlockAssociationSet': [{'CidrBlock': '10.20.0.0/16'}]}]}

    def _ec2_describe_subnets(self, options: dict) -> dict:
        return {'Subnets': [{'SubnetId': subnet, 'VpcId': 'vpc-0a1b2c3d', 'AvailabilityZone': HOME_REGION + zone,
                             'AvailableIpAddressCount': 200, 'OwnerId': self._vpc_owner()}
                            for subnet, zone in (('subnet-0a1b2c3d', 'a'), ('subnet-0b2c3d4e', 'b'))]}

    def _ec2_describe_vpc_endpoints(self, options: dict) -> dict:
        endpoints = [{'VpcEndpointId': f'vpce-{index}', 'VpcId': 'vpc-0a1b2c3d', 'VpcEndpointType': 'Interface',
                      'PrivateDnsEnabled': True, 'State': 'available', 'ServiceName': name}
                     for index, name in enumerate(self._endpoint_services())]
        for wanted in options.get('filters', ()):
            if match := re.fullmatch(r'Name=service-name,Values=(.+)', wanted):
                endpoints = [item for item in endpoints if item['ServiceName'] in match[1].split(',')]
        return {'VpcEndpoints': endpoints}

    def _vpc_owner(self) -> str:
        return self.setup.get('vpc_owner', ACCOUNT_ID)

    def _endpoint_services(self) -> list[str]:
        return [f'com.amazonaws.{HOME_REGION}.{service}' for service in self.setup.get('endpoints', ())]

    def _acm_describe_certificate(self, options: dict) -> dict:
        [arn] = options['certificate-arn']
        record = next(value for name, value in VALIDATION_RECORDS.items() if arn.endswith(name))
        domain = self.stack['parameters']['DomainNames'].split(',')[0]
        return {'Certificate': {'CertificateArn': arn, 'Status': 'PENDING_VALIDATION', 'DomainValidationOptions': [
            {'DomainName': domain, 'ResourceRecord': {
                'Name': f'{record}.{domain}.', 'Type': 'CNAME', 'Value': f'{record}.acm-validations.aws.'}}]}}

    def _sns_list_subscriptions_by_topic(self, options: dict) -> dict:
        confirmed = self.setup.get('email') == 'confirmed'
        return {'Subscriptions': [{'Protocol': 'email', 'Endpoint': 'ana@example.org', 'TopicArn': TOPIC_ARN,
                                   'SubscriptionArn': f'{TOPIC_ARN}:1' if confirmed else 'PendingConfirmation'}]}

    def _sns_get_topic_attributes(self, options: dict) -> dict:
        confirmed = self.setup.get('email') == 'confirmed'
        return {'Attributes': {'TopicArn': TOPIC_ARN, 'SubscriptionsConfirmed': str(int(confirmed)),
                               'SubscriptionsPending': str(int(not confirmed))}}

    def _cloudwatch_describe_alarms(self, options: dict) -> dict:
        return {'MetricAlarms': [{'AlarmName': name, 'StateValue': 'OK',
                                  'AlarmArn': f'arn:aws:cloudwatch:{HOME_REGION}:{ACCOUNT_ID}:alarm:{name}'}
                                 for name in options.get('alarm-names', ())]}

    # The stack.

    def _stack(self, options: dict) -> dict:
        named = options.get('stack-name', ['honua'])[0]
        elsewhere = options.get('region', [HOME_REGION])[0] != HOME_REGION
        if self.stack is None or elsewhere or named not in (self.stack['name'], self._stack_id()):
            raise AwsError('ValidationError', f'Stack with id {named} does not exist')
        return self.stack

    def _stack_id(self) -> str:
        return f'arn:aws:cloudformation:{HOME_REGION}:{ACCOUNT_ID}:stack/{self.stack["name"]}/11111111-2222'

    def _cloudformation_describe_stacks(self, options: dict) -> dict:
        if self.stack is None and 'stack-name' not in options:
            return {'Stacks': []}
        stack = self._stack(options)
        return {'Stacks': [{'StackName': stack['name'], 'StackId': self._stack_id(), 'StackStatus': stack['status'],
                            'CreationTime': WHEN, 'EnableTerminationProtection': self.termination_protected,
                            'Parameters': [{'ParameterKey': name, 'ParameterValue': value}
                                           for name, value in stack['parameters'].items()],
                            'Outputs': self._outputs(stack)}]}

    def _outputs(self, stack: dict) -> list[dict]:
        if stack['status'] not in ('CREATE_COMPLETE', 'UPDATE_COMPLETE'):
            return []
        values = {'HonuaUrl': SITE, 'ConsoleUrl': f'{SITE}/console/', 'OpsNotificationTopicArn': TOPIC_ARN,
                  'WatchdogStatus': 'Active', 'ConfigRecorderOwner': 'stack',
                  'CloudFrontDomain': SITE.removeprefix('https://')}
        context = TemplateContext(self.choice.template, {
            'StackName': stack['name'], 'StackId': self._stack_id(),
            'Parameters': [{'ParameterKey': name, 'ParameterValue': value}
                           for name, value in stack['parameters'].items()]})
        return [{'OutputKey': name, 'OutputValue': values.get(name, f'example-{name}')}
                for name, output in (self.choice.template.get('Outputs') or {}).items()
                if 'Condition' not in output or context.eval_condition(output['Condition'])]

    def _cloudformation_list_stacks(self, options: dict) -> dict:
        if self.stack is None:
            return {'StackSummaries': []}
        return {'StackSummaries': [{'StackName': self.stack['name'], 'StackStatus': self.stack['status']}]}

    def _cloudformation_list_stack_resources(self, options: dict) -> dict:
        stack = self._stack(options)
        return {'StackResourceSummaries': [self._resource(stack, name) for name in self.choice.template['Resources']]}

    @staticmethod
    def _resource(stack: dict, name: str) -> dict:
        physical = f'{stack["name"]}-{name}'
        if name in VALIDATION_RECORDS:
            physical = f'arn:aws:acm:{HOME_REGION}:{ACCOUNT_ID}:certificate/{name}'
        waiting = stack['status'] == 'CREATE_IN_PROGRESS' and name in VALIDATION_RECORDS
        return {'LogicalResourceId': name, 'PhysicalResourceId': physical,
                'ResourceStatus': 'CREATE_IN_PROGRESS' if waiting else 'CREATE_COMPLETE'}

    def _cloudformation_describe_stack_resources(self, options: dict) -> dict:
        return {'StackResources': self._cloudformation_list_stack_resources(options)['StackResourceSummaries']}

    def _cloudformation_describe_stack_resource(self, options: dict) -> dict:
        return {'StackResourceDetail': self._resource(self._stack(options), options['logical-resource-id'][0])}

    def _cloudformation_describe_stack_events(self, options: dict) -> dict:
        self._stack(options)
        return {'StackEvents': list(reversed(self.events))}

    def _cloudformation_get_stack_policy(self, options: dict) -> dict:
        self._stack(options)
        return {'StackPolicyBody': self.policy} if self.policy else {}

    def _cloudformation_set_stack_policy(self, options: dict) -> dict:
        status = self._stack(options)['status']
        if status.endswith('_IN_PROGRESS'):
            raise AwsError('ValidationError', f'SetStackPolicy cannot be called when stack is in the {status} state')
        self.policy = options['stack-policy-body'][0]
        return {}

    def _cloudformation_update_termination_protection(self, options: dict) -> dict:
        self._stack(options)
        self.termination_protected = 'enable-termination-protection' in options
        return {'StackId': self._stack_id()}

    def _cloudformation_get_template_summary(self, options: dict) -> dict:
        return {'Parameters': [{'ParameterKey': name, **schema} for name, schema in self.choice.parameters.items()]}

    def _cloudformation_create_change_set(self, options: dict) -> dict:
        return self._change_set(options, options.get('change-set-type', ['UPDATE'])[0])

    def _change_set(self, options: dict, kind: str) -> dict:
        body = options.get('template-body', [''])[0]
        if len(body) > INLINE_TEMPLATE_LIMIT or 'template-url' not in options and 'use-previous-template' not in options:
            raise AwsError('ValidationError', "Value at 'templateBody' failed to satisfy constraint: Member must have "
                                              f'length less than or equal to {INLINE_TEMPLATE_LIMIT}')
        exists = self.stack is not None and self.stack['status'] != 'REVIEW_IN_PROGRESS'
        if exists == (kind == 'CREATE'):
            raise AwsError('ValidationError', f'Stack {options["stack-name"][0]} '
                                              + ('already exists' if exists else 'does not exist'))
        if exists and self.stack['status'] == 'ROLLBACK_COMPLETE':
            raise AwsError('ValidationError', 'Stack is in ROLLBACK_COMPLETE state and can not be updated.')
        parameters = self._change_set_parameters(options.get('parameters', []))
        name = options.get('change-set-name', ['direct'])[0]
        self.change_sets[name] = {'kind': kind, 'parameters': parameters}
        if not exists:
            self.stack = {'name': options['stack-name'][0], 'status': 'REVIEW_IN_PROGRESS', 'parameters': {}}
        return {'Id': f'arn:aws:cloudformation:{HOME_REGION}:{ACCOUNT_ID}:changeSet/{name}/1', 'StackId': self._stack_id()}

    def _change_set_parameters(self, supplied: list[str]) -> dict[str, str]:
        previous = self.stack['parameters'] if self.stack else {}
        values = {}
        for item in parameter_items(supplied):
            name = item['ParameterKey']
            keep = str(item.get('UsePreviousValue', '')).lower() == 'true'
            values[name] = previous.get(name, '') if keep else str(item['ParameterValue'])
        if unknown := sorted(set(values) - set(self.choice.parameters)):
            raise AwsError('ValidationError', f'Parameters: {unknown} do not exist in the template')
        answer = json.dumps({'region': HOME_REGION, 'parameters': values, 'unresolved': []})
        checks = self.choice.score(Task('change-set', '', {'region': HOME_REGION}), answer, {})
        refused = [check.correction for check in checks if not check.passed and check.name.startswith(('schema:', 'rule:'))]
        if refused:
            raise AwsError('ValidationError', ' '.join(refused))
        return self._with_defaults(values)

    def _cloudformation_describe_change_set(self, options: dict) -> dict:
        change_set = self._find_change_set(options)
        action = 'Add' if change_set['kind'] == 'CREATE' else 'Modify'
        return {'ChangeSetName': options['change-set-name'][0], 'Status': 'CREATE_COMPLETE',
                'ExecutionStatus': 'AVAILABLE',
                'Parameters': [{'ParameterKey': name, 'ParameterValue': value}
                               for name, value in change_set['parameters'].items()],
                'Changes': [{'Type': 'Resource', 'ResourceChange': {'Action': action, 'LogicalResourceId': name}}
                            for name in self.choice.template['Resources']]}

    def _cloudformation_list_change_sets(self, options: dict) -> dict:
        return {'Summaries': [{'ChangeSetName': name, 'Status': 'CREATE_COMPLETE'} for name in self.change_sets]}

    def _find_change_set(self, options: dict) -> dict:
        name = options['change-set-name'][0].split('changeSet/')[-1].split('/')[0]
        if name not in self.change_sets:
            raise AwsError('ChangeSetNotFound', f'ChangeSet [{name}] does not exist')
        return self.change_sets[name]

    def _cloudformation_delete_change_set(self, options: dict) -> dict:
        self._find_change_set(options)
        del self.change_sets[options['change-set-name'][0].split('changeSet/')[-1].split('/')[0]]
        return {}

    def _cloudformation_execute_change_set(self, options: dict) -> dict:
        change_set = self._find_change_set(options)
        self.change_sets = {}
        self.stack['parameters'] = change_set['parameters']
        if change_set['kind'] == 'UPDATE':
            self.stack['status'] = 'UPDATE_COMPLETE'
        else:
            self._record_progress(self._create_failure(change_set['parameters']))
        return {}

    def _cloudformation_create_stack(self, options: dict) -> dict:
        created = self._change_set(options, 'CREATE')
        self._cloudformation_execute_change_set({'change-set-name': ['direct']})
        self.termination_protected = 'enable-termination-protection' in options
        return {'StackId': created['StackId']}

    def _cloudformation_update_stack(self, options: dict) -> dict:
        updated = self._change_set(options, 'UPDATE')
        self._cloudformation_execute_change_set({'change-set-name': ['direct']})
        return {'StackId': updated['StackId']}

    def _create_failure(self, parameters: dict[str, str]) -> tuple[str, str] | None:
        """The resource that fails first and its reason, from the same facts the real template looks at."""
        clashes = [name for name in self._endpoint_services()
                   if name.endswith('.guardduty-data') or parameters['Protection'] != 'Watch']
        if parameters['ExistingVpcId'] and clashes:
            return 'VpcNetworks', ('ExistingVpcId already has endpoints this stack creates (' + ', '.join(clashes)
                                   + '); see the README section on reusing a VPC')
        if self.setup.get('server_image') == 'missing':
            return 'BackupSettings', 'A qualified managed-key server image digest is required'
        if self.setup.get('recorder') == 'stopped':
            return 'ConfigRecorder', 'The AWS Config recorder agency-recorder is stopped; start it before installing'
        return None

    def _record_progress(self, failure: tuple[str, str] | None) -> None:
        self._event(self.stack['name'], 'CREATE_IN_PROGRESS', 'User Initiated')
        parameters = self.stack['parameters']
        if failure:
            self._event(failure[0], 'CREATE_FAILED', f'Received response status [FAILED] from custom resource. {failure[1]}')
            self._event('BackupSettings', 'CREATE_FAILED', 'Resource creation cancelled')
            self._event(self.stack['name'], 'ROLLBACK_COMPLETE', '')
            self.stack['status'] = 'ROLLBACK_COMPLETE'
        elif parameters['DomainNames'] and not parameters['HostedZoneId'] and not parameters['AcmCertificateArn']:
            for name in VALIDATION_RECORDS:
                self._event(name, 'CREATE_IN_PROGRESS', 'Resource creation Initiated')
            self.stack['status'] = 'CREATE_IN_PROGRESS'
        else:
            self._event(self.stack['name'], 'CREATE_COMPLETE', '')
            self.stack['status'] = 'CREATE_COMPLETE'

    def _event(self, resource: str, status: str, reason: str) -> None:
        self.events.append({'Timestamp': WHEN, 'StackName': self.stack['name'], 'LogicalResourceId': resource,
                            'ResourceStatus': status, 'ResourceStatusReason': reason})

    def _cloudformation_delete_stack(self, options: dict) -> dict:
        try:
            stack = self._stack(options)
        except AwsError:
            return {}
        if self.termination_protected:
            raise AwsError('ValidationError', f'Stack [{stack["name"]}] cannot be deleted while TerminationProtection is enabled')
        if stack['status'] != 'ROLLBACK_COMPLETE' and stack['parameters']['DeletionProtection'] != 'false':
            self._event('Database', 'DELETE_FAILED', 'Cannot delete protected DB Instance')
            stack['status'] = 'DELETE_FAILED'
        else:
            self.stack = None
        return {}

    def wait(self, waiter: str, options: dict) -> None:
        """Time passes only here: a waiter ends at once, either satisfied or at its limit."""
        if waiter == 'change-set-create-complete':
            self._find_change_set(options)
            return
        status = self.stack['status'] if self.stack else 'DELETE_COMPLETE'
        if status != waiter.removeprefix('stack-').replace('-', '_').upper():
            raise AwsError('Waiter', f'Waiter {waiter} failed: Max attempts exceeded; the stack is {status}')

    @property
    def is_ready(self) -> bool:
        return self.stack is not None and self.stack['status'] in ('CREATE_COMPLETE', 'UPDATE_COMPLETE')

    def summary(self) -> dict:
        return {'status': self.stack['status'] if self.stack else None,
                'parameters': self.stack['parameters'] if self.stack else {},
                'protected': self.termination_protected and self.policy is not None}


def parameter_items(supplied: list[str]) -> list[dict]:
    """Both spellings the CLI takes: one JSON list, or `ParameterKey=…,ParameterValue=…` words."""
    if len(supplied) == 1 and supplied[0].lstrip().startswith('['):
        return json.loads(supplied[0])
    return [dict(part.split('=', 1) for part in re.split(r',(?=(?:ParameterValue|UsePreviousValue)=)', word))
            for word in supplied]
