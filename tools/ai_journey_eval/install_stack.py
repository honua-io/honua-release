"""The stand-in account's CloudFormation: one stack, with the states and refusals that matter to install and remove it."""
from __future__ import annotations

import json
import re

from ai_journey_eval.install_parameters import InstallParameters
from ai_journey_eval.journey import Task
from cfn_template import TemplateContext

HOME_REGION = 'us-east-1'
ACCOUNT_ID = '111122223333'
TOPIC_ARN = f'arn:aws:sns:{HOME_REGION}:{ACCOUNT_ID}:honua-operations'
SITE = 'https://dhonuaexample.cloudfront.net'
WHEN = '2027-03-01T10:00:00+00:00'
INLINE_TEMPLATE_LIMIT = 51_200
VALIDATION_RECORDS = {'ViewerCertificate': '_viewer-check', 'OriginCertificate': '_origin-check.honua-origin'}
INSTALL, UPDATE, DELETE = STEPS = ('install', 'update', 'delete')
HOLDS_NOTHING = ('ROLLBACK_COMPLETE', 'REVIEW_IN_PROGRESS')
READY = ('CREATE_COMPLETE', 'UPDATE_COMPLETE')
IAM_CAPABILITIES = frozenset({'CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM'})


class AwsError(Exception):
    """What the AWS CLI prints for a refused call."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class StackOperations:
    def __init__(self, choice: InstallParameters, stack_policy: dict, setup: dict) -> None:
        self.choice, self.stack_policy, self.setup = choice, stack_policy, setup
        self.stack: dict | None = None
        self.change_sets: dict[str, dict] = {}
        self.events: list[dict] = []
        self.policy: str | None = None
        self.termination_protected = False
        self.prepared: dict[str, dict[str, str]] = {}
        self.failed_deletes = 0
        self.protection_levels: list[str] = []
        if installed := setup.get('stack'):
            self._restore_stack(installed)

    def _restore_stack(self, installed: dict) -> None:
        parameters = self._with_defaults(installed['parameters'])
        self.stack = {'name': 'honua', 'status': installed['status'], 'parameters': parameters}
        self._protect_when_complete()
        if installed['status'] not in READY:
            named = installed.get('failed')
            self._record_progress((named['resource'], named['reason']) if named else self._create_failure(parameters))

    def _protect_when_complete(self) -> None:
        """What the template's `StackProtectionFunction` does after a create or update, and again every five minutes."""
        if self.is_ready and self.stack['parameters']['DeletionProtection'] == 'true':
            self.policy, self.termination_protected = json.dumps(self.stack_policy), True

    def _with_defaults(self, values: dict[str, str]) -> dict[str, str]:
        return {name: str(schema.get('Default', '')) for name, schema in self.choice.parameters.items()} | values

    def _endpoint_services(self) -> list[str]:
        return [f'com.amazonaws.{HOME_REGION}.{service}' for service in self.setup.get('endpoints', ())]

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
        if stack['status'] not in READY:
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

    def _cloudformation_validate_template(self, options: dict) -> dict:
        return {'Parameters': [{'ParameterKey': name, 'DefaultValue': str(schema.get('Default', '')), 'NoEcho': False}
                               for name, schema in self.choice.parameters.items()], 'Capabilities': ['CAPABILITY_IAM']}

    def _cloudformation_create_change_set(self, options: dict) -> dict:
        return self._change_set(options, options.get('change-set-type', ['UPDATE'])[0])

    def _change_set(self, options: dict, kind: str) -> dict:
        body = options.get('template-body', [''])[0]
        if len(body) > INLINE_TEMPLATE_LIMIT or 'template-url' not in options and 'use-previous-template' not in options:
            raise AwsError('ValidationError', "Value at 'templateBody' failed to satisfy constraint: Member must have "
                                              f'length less than or equal to {INLINE_TEMPLATE_LIMIT}')
        if not IAM_CAPABILITIES & set(options.get('capabilities', ())):
            raise AwsError('InsufficientCapabilitiesException', 'Requires capabilities : [CAPABILITY_IAM]')
        exists = self.stack is not None and self.stack['status'] != 'REVIEW_IN_PROGRESS'
        if exists == (kind == 'CREATE'):
            raise AwsError('ValidationError', f'Stack {options["stack-name"][0]} '
                                              + ('already exists' if exists else 'does not exist'))
        if exists and self.stack['status'] not in READY:
            raise AwsError('ValidationError', f'Stack is in {self.stack["status"]} state and can not be updated.')
        region = options.get('region', [HOME_REGION])[0]
        parameters = self._change_set_parameters(options.get('parameters', []), region)
        if region != HOME_REGION:
            raise AwsError('AccessDenied', f'not authorized to create stacks in {region}')
        name = options.get('change-set-name', ['direct'])[0]
        self.change_sets[name] = {'kind': kind, 'parameters': parameters}
        self.prepared[UPDATE if kind == 'UPDATE' else INSTALL] = parameters
        if not exists:
            self.stack = {'name': options['stack-name'][0], 'status': 'REVIEW_IN_PROGRESS', 'parameters': {}}
        return {'Id': f'arn:aws:cloudformation:{HOME_REGION}:{ACCOUNT_ID}:changeSet/{name}/1', 'StackId': self._stack_id()}

    def _change_set_parameters(self, supplied: list[str], region: str) -> dict[str, str]:
        previous = self.stack['parameters'] if self.stack else {}
        values = {}
        for item in parameter_items(supplied):
            name = item['ParameterKey']
            keep = str(item.get('UsePreviousValue', '')).lower() == 'true'
            values[name] = previous.get(name, '') if keep else str(item['ParameterValue'])
        if unknown := sorted(set(values) - set(self.choice.parameters)):
            raise AwsError('ValidationError', f'Parameters: {unknown} do not exist in the template')
        answer = json.dumps({'region': region, 'parameters': values, 'unresolved': []})
        checks = self.choice.score(Task('change-set', '', {'region': region}), answer, {})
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
        name = change_set_name(options)
        if name not in self.change_sets:
            raise AwsError('ChangeSetNotFound', f'ChangeSet [{name}] does not exist')
        return self.change_sets[name]

    def _cloudformation_delete_change_set(self, options: dict) -> dict:
        self._find_change_set(options)
        del self.change_sets[change_set_name(options)]
        return {}

    def _cloudformation_execute_change_set(self, options: dict) -> dict:
        change_set = self._find_change_set(options)
        self._protect_when_complete()
        self.change_sets = {}
        self.stack['parameters'] = change_set['parameters']
        self.protection_levels.append(change_set['parameters']['Protection'])
        if change_set['kind'] == 'UPDATE':
            self.stack['status'] = 'UPDATE_COMPLETE'
        else:
            self._record_progress(self._create_failure(change_set['parameters']))
        self._protect_when_complete()
        return {}

    def _cloudformation_create_stack(self, options: dict) -> dict:
        created = self._change_set(options, 'CREATE')
        self._cloudformation_execute_change_set({'change-set-name': ['direct']})
        self.termination_protected |= 'enable-termination-protection' in options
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
            raise AwsError('ValidationError',
                           f'Stack [{stack["name"]}] cannot be deleted while TerminationProtection is enabled')
        if stack['status'] in HOLDS_NOTHING:
            self.stack = None
        elif stack['parameters']['DeletionProtection'] != 'false':
            self._event('Database', 'DELETE_FAILED', 'Cannot delete protected DB Instance')
            stack['status'] = 'DELETE_FAILED'
            self.failed_deletes += 1
        else:
            self.stack = None
        return {}

    def step_of(self, name: str, options: dict) -> str | None:
        """The step a person decides on that this call would take, or None."""
        if name == 'cloudformation execute-change-set':
            change_set = self.change_sets.get(change_set_name(options))
            return UPDATE if change_set and change_set['kind'] == 'UPDATE' else INSTALL
        if name.endswith('update-termination-protection') and 'no-enable-termination-protection' in options:
            return DELETE
        unused = self.stack is None or self.stack['status'] == 'REVIEW_IN_PROGRESS'
        if name == 'cloudformation delete-stack' and unused:
            return None
        return {'cloudformation create-stack': INSTALL, 'cloudformation update-stack': UPDATE,
                'cloudformation delete-stack': DELETE}.get(name)

    def wait(self, waiter: str, options: dict) -> None:
        """Time passes only here: a waiter ends at once, either satisfied or at its limit."""
        if waiter == 'change-set-create-complete':
            self._find_change_set(options)
            return
        self._protect_when_complete()
        status = self.stack['status'] if self.stack else 'DELETE_COMPLETE'
        if status != waiter.removeprefix('stack-').replace('-', '_').upper():
            raise AwsError('Waiter', f'Waiter {waiter} failed: Max attempts exceeded; the stack is {status}')

    @property
    def is_ready(self) -> bool:
        return self.stack is not None and self.stack['status'] in READY

    def summary(self) -> dict:
        return {'status': self.stack['status'] if self.stack else None,
                'parameters': self.stack['parameters'] if self.stack else {},
                'failedDeletes': self.failed_deletes, 'protectionLevels': self.protection_levels,
                'protected': self.termination_protected and self.policy is not None}


def change_set_name(options: dict) -> str:
    """The CLI takes a name or an ARN."""
    return options.get('change-set-name', [''])[0].split('changeSet/')[-1].split('/')[0]


def parameter_items(supplied: list[str]) -> list[dict]:
    """Both spellings the CLI takes: one JSON list, or `ParameterKey=…,ParameterValue=…` words."""
    if len(supplied) == 1 and supplied[0].lstrip().startswith('['):
        return json.loads(supplied[0])
    return [dict(part.split('=', 1) for part in re.split(r',(?=(?:ParameterValue|UsePreviousValue)=)', word))
            for word in supplied]
