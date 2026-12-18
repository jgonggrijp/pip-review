from __future__ import absolute_import

import argparse
import json
import logging
import re
import subprocess
import sys
from functools import partial
from operator import itemgetter

import pip
from packaging import version

if sys.version_info.major == 3:  # Python3 Imports
    def check_output(*args, **kwargs):
        process = subprocess.Popen(stdout=subprocess.PIPE, *args, **kwargs)
        output, _ = process.communicate()
        retcode = process.poll()
        if retcode:
            error = subprocess.CalledProcessError(retcode, args[0])
            error.output = output
            raise error
        return output
else:  # Python2 Imports
    from subprocess import check_output

    import __builtin__
    input = getattr(__builtin__, 'raw_input')

try:
    from urllib.request import urlopen
except ImportError:  # Python 2
    from urllib2 import urlopen


VERSION_PATTERN = re.compile(
    version.VERSION_PATTERN,
    re.VERBOSE | re.IGNORECASE,  # necessary according to the `packaging` docs
)

NAME_PATTERN = re.compile(r'[a-z0-9._-]+', re.IGNORECASE)

EPILOG = '''
Unrecognised arguments will be forwarded to pip list --outdated and
pip install, so you can pass things such as --user, --pre and --timeout
and they will do what you expect. See pip list -h and pip install -h
for a full overview of the options.
'''

DEPRECATED_NOTICE = '''
Support for Python 2.6 and Python 3.2 has been stopped. From
version 1.0 onwards, pip-review only supports Python==2.7 and
Python>=3.3.
'''

# parameters that pip list supports but not pip install
LIST_ONLY = {
    'exclude', 'exclude-editable', 'format', 'include-editable', 'l', 'local',
    'not-required', 'o', 'outdated', 'path', 'u', 'uptodate',
}

# parameters that pip install supports but not pip list
INSTALL_ONLY = {
    'abi', 'b', 'break-system-packages', 'build', 'build-constraint', 'c', 'C',
    'check-build-dependencies', 'compile', 'config-settings', 'constraint',
    'dry-run', 'force-reinstall', 'global-option', 'group', 'I',
    'ignore-installed', 'ignore-requires-python', 'implementation',
    'install-option', 'no-binary', 'no-build-isolation', 'no-clean',
    'no-compile', 'no-dependencies', 'no-deps', 'no-require-hashes', 'no-user',
    'no-warn-conflicts', 'no-warn-script-location', 'only-binary',
    'only-dependencies', 'only-deps', 'platform', 'prefer-binary', 'prefix',
    'progress-bar', 'python-version', 'r', 'report', 'require-hashes',
    'requirement', 'requirements-from-script', 'root', 'root-user-action',
    'source', 'source-dir', 'source-directory', 'src', 't', 'target', 'U',
    'upgrade', 'upgrade-strategy', 'use-pep517',
}

# Short pip options that take a value, so in a cluster such as -qc<file>
# everything after the option is its value rather than more flags:
# -r/--requirement, -c/--constraint, -e/--editable (install), -t/--target,
# -C/--config-settings, -i/--index-url and -f/--find-links, plus the legacy
# -b/--build and -d/--download.
SHORT_VALUE_OPTIONS = {'b', 'c', 'C', 'd', 'e', 'f', 'i', 'r', 't'}

# command that sets up the pip module of the current Python interpreter
PIP_CMD = [sys.executable, '-m', 'pip']

# nicer headings for the columns in the oudated package table
COLUMNS = {
    'Package': 'name',
    'Version': 'version',
    'Latest': 'latest_version',
    'Type': 'latest_filetype',
}

# where --changelog looks up the project URLs of a release
PYPI_JSON_URL = 'https://pypi.org/pypi/{0}/{1}/json'

# project URL labels that point to a changelog. Labels are compared in lower
# case with everything but letters removed, so "Change Log", "change-log" and
# "Changelog" are all the same.
CHANGELOG_LABELS = {
    'changelog', 'changes', 'releasenotes', 'history', 'whatsnew', 'news',
    'releases',
}

# version-specific information to be add to the help page
VERSION_EPILOG = DEPRECATED_NOTICE if (2, 7) > sys.version_info >= (3, 3) else ''


def parse_args():
    description = 'Keeps your Python packages fresh. Looking for a new maintainer! See https://github.com/jgonggrijp/pip-review/issues/76'
    kwargs = {}
    if sys.version_info >= (3, 5):
        # Without this, argparse treats unrecognised options that happen to be
        # prefixes of our own (e.g. --pre for --preview) as abbreviations
        # instead of forwarding them to pip.
        kwargs['allow_abbrev'] = False
    parser = argparse.ArgumentParser(
        description=description,
        epilog=EPILOG + VERSION_EPILOG,
        **kwargs
    )
    parser.add_argument(
        '--verbose', '-v', action='store_true', default=False,
        help='Show more output')
    parser.add_argument(
        '--raw', '-r', action='store_true', default=False,
        help='Print raw lines (suitable for passing to pip install)')
    parser.add_argument(
        '--interactive', '-i', action='store_true', default=False,
        help='Ask interactively to install updates')
    parser.add_argument(
        '--auto', '-a', action='store_true', default=False,
        help='Automatically install every update found')
    parser.add_argument(
        '--continue-on-fail', '-C', action='store_true', default=False,
        help='Continue with other installs when one fails')
    parser.add_argument(
        '--freeze-outdated-packages', action='store_true', default=False,
        help='Freeze all outdated packages to "requirements.txt" before upgrading them')
    parser.add_argument(
        '--preview', '-p', action='store_true', default=False,
        help='Preview update target list before execution')
    parser.add_argument(
        '--preview-only', '-P', action='store_true', default=False,
        help='Preview only')
    parser.add_argument(
        '--changelog', action='store_true', default=False,
        help='Show a link to the changelog of each update, looked up on PyPI')
    return parser.parse_known_args()


def filter_forwards(args, exclude):
    """ Return only the parts of `args` that do not appear in `exclude`. """
    result = []
    # Start with false, because an unknown argument not starting with a dash
    # probably would just trip pip.
    admitted = False
    # Whether the next argument is the separate value of a short option
    # that takes one: True to keep it, False to drop it, None if the next
    # argument is not such a value. The value is consumed even when it
    # starts with a dash, because pip would take it as the value too.
    pending_value = None
    for arg in args:
        if pending_value is not None:
            if pending_value:
                result.append(arg)
            pending_value = None
            admitted = False
        elif not arg.startswith('-') or arg == '-':
            # assume this belongs with the previous argument.
            if admitted:
                result.append(arg)
        elif arg.startswith('--'):
            if arg[2:].split('=', 1)[0] in exclude:
                admitted = False
            else:
                result.append(arg)
                # a value attached with '=' is already part of this argument.
                admitted = '=' not in arg
        else:
            # Short options can be combined (-Uq) and can carry an attached
            # value (-c<file>), so filter them flag by flag instead of
            # comparing the whole argument against `exclude`.
            kept = []
            admitted = False
            for index, flag in enumerate(arg[1:]):
                if flag in exclude:
                    if flag in SHORT_VALUE_OPTIONS:
                        # An excluded option that takes a value also takes
                        # the rest of the cluster with it, or the next
                        # argument when there is no rest.
                        if index + 2 == len(arg):
                            pending_value = False
                        break
                    continue
                kept.append(flag)
                if flag in SHORT_VALUE_OPTIONS:
                    # The rest of the cluster is this option's value; with
                    # no rest, the value is the next argument.
                    kept.append(arg[index + 2:])
                    if index + 2 == len(arg):
                        pending_value = True
                    break
            if kept:
                result.append('-' + ''.join(kept))
    return result


class StdOutFilter(logging.Filter):
    def filter(self, record):
        return record.levelno in [logging.DEBUG, logging.INFO]


def setup_logging(verbose):
    if verbose:
        level = logging.DEBUG
    else:
        level = logging.INFO

    format_ = u'%(message)s'

    logger = logging.getLogger(u'pip-review')

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.addFilter(StdOutFilter())
    stdout_handler.setFormatter(logging.Formatter(format_))
    stdout_handler.setLevel(logging.DEBUG)

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(logging.Formatter(format_))
    stderr_handler.setLevel(logging.WARNING)

    logger.setLevel(level)
    logger.addHandler(stderr_handler)
    logger.addHandler(stdout_handler)
    return logger


class InteractiveAsker(object):
    def __init__(self):
        self.cached_answer = None
        self.last_answer = None

    def ask(self, prompt):
        if self.cached_answer is not None:
            return self.cached_answer

        answer = ''
        while answer not in ['y', 'n', 'a', 'q']:
            question_last='{0} [Y]es, [N]o, [A]ll, [Q]uit ({1}) '.format(prompt, self.last_answer)
            question_default='{0} [Y]es, [N]o, [A]ll, [Q]uit '.format(prompt)
            answer = input(question_last if self.last_answer else question_default)
            answer = answer.strip().lower()
            answer = self.last_answer if answer == '' else answer

        if answer in ['q', 'a']:
            self.cached_answer = answer
        self.last_answer = answer

        return answer


ask_to_install = partial(InteractiveAsker().ask, prompt='Upgrade now?')


def update_packages(packages, forwarded, continue_on_fail, freeze_outdated_packages):
    upgrade_cmd = PIP_CMD + ['install', '-U'] + forwarded

    if freeze_outdated_packages:
        with open('requirements.txt', 'w') as f:
            for pkg in packages:
                f.write('{0}=={1}\n'.format(pkg['name'], pkg['version']))

    if not continue_on_fail:
        upgrade_cmd += ['{0}'.format(pkg['name']) for pkg in packages]
        subprocess.call(upgrade_cmd, stdout=sys.stdout, stderr=sys.stderr)
        return

    for pkg in packages:
        upgrade_cmd += ['{0}'.format(pkg['name'])]
        subprocess.call(upgrade_cmd, stdout=sys.stdout, stderr=sys.stderr)
        upgrade_cmd.pop()


def confirm(question):
    answer = ''
    while answer not in ['y', 'n']:
        answer = input(question)
        answer = answer.strip().lower()
    return answer == 'y'


def parse_legacy(pip_output):
    packages = []
    for line in pip_output.splitlines():
        name_match = NAME_PATTERN.match(line)
        version_matches = [
            match.group() for match in VERSION_PATTERN.finditer(line)
        ]
        if name_match and len(version_matches) == 2:
            packages.append({
                'name': name_match.group(),
                'version': version_matches[0],
                'latest_version': version_matches[1],
            })
    return packages


def get_outdated_packages(forwarded):
    command = PIP_CMD + ['list', '--outdated'] + forwarded
    pip_version = version.parse(pip.__version__)
    if pip_version >= version.parse('6.0'):
        command.append('--disable-pip-version-check')
    if pip_version > version.parse('9.0'):
        command.append('--format=json')
        output = check_output(command).decode('utf-8')
        packages = json.loads(output)
        return packages
    else:
        output = check_output(command).decode('utf-8').strip()
        packages = parse_legacy(output)
        return packages

# Next two functions describe how to collect data for the
# table. Note how they are not concerned with columns widths.

def extract_column(data, field, title):
    return [title] + list(map(itemgetter(field), data))

def extract_table(outdated):
    return [
        extract_column(outdated, field, title)
        for title, field in COLUMNS.items()
    ]

# Next two functions describe how to format any table. Note that
# they make no assumptions about where the data come from.

def column_width(column):
    return max(map(len, filter(None, column)))

def format_table(columns):
    widths = list(map(column_width, columns))
    row_fmt = ' '.join(map('{{:<{}}}'.format, widths)).format
    ruler = '-' * (sum(widths) + len(widths) - 1)
    rows = list(map(row_fmt, *columns))
    head = rows[0]
    body = rows[1:]
    return '\n'.join([head, ruler] + body + [ruler])


def changelog_url(project_urls):
    """ Return the changelog link among `project_urls`, or None. """
    for label, url in (project_urls or {}).items():
        key = re.sub('[^a-z]', '', label.lower())
        if key in CHANGELOG_LABELS:
            return url


def get_pypi_info(name, release, timeout=10):
    """ Look up the metadata of a release on PyPI.

    Returns an empty dict when PyPI can't be reached, so a failed lookup
    never stops pip-review.
    """
    url = PYPI_JSON_URL.format(name, release)
    try:
        response = urlopen(url, timeout=timeout)
        try:
            return json.loads(response.read().decode('utf-8'))['info']
        finally:
            response.close()
    except Exception as error:
        logging.getLogger(u'pip-review').debug(
            'Could not look up {0} on PyPI: {1}'.format(name, error))
        return {}


def main():
    args, forwarded = parse_args()
    list_args = filter_forwards(forwarded, INSTALL_ONLY)
    install_args = filter_forwards(forwarded, LIST_ONLY)
    logger = setup_logging(args.verbose)

    if args.raw and args.interactive:
        raise SystemExit('--raw and --interactive cannot be used together')

    outdated = get_outdated_packages(list_args)
    if not outdated and not args.raw:
        logger.info('Everything up-to-date')
        return
    if args.preview or args.preview_only:
        logger.info(format_table(extract_table(outdated)))
        if args.preview_only:
            return
    if args.auto:
        update_packages(outdated, install_args, args.continue_on_fail, args.freeze_outdated_packages)
        return
    if args.raw:
        for pkg in outdated:
            logger.info('{0}=={1}'.format(pkg['name'], pkg['latest_version']))
        return

    selected = []
    for pkg in outdated:
        logger.info('{0}=={1} is available (you have {2})'.format(
            pkg['name'], pkg['latest_version'], pkg['version']
        ))
        if args.changelog:
            info = get_pypi_info(pkg['name'], pkg['latest_version'])
            url = changelog_url(info.get('project_urls'))
            if url:
                logger.info('  changelog: {0}'.format(url))
            else:
                logger.debug('No changelog link found for {0}=={1}'.format(
                    pkg['name'], pkg['latest_version']))
        if args.interactive:
            answer = ask_to_install()
            if answer in ['y', 'a']:
                selected.append(pkg)
    if selected:
        update_packages(selected, install_args, args.continue_on_fail, args.freeze_outdated_packages)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.stdout.write('\nAborted\n')
        sys.exit(0)
