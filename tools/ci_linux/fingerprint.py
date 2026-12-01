"""Compare an isolated candidate with public, recorded PROD runtime fingerprints.

Only an in-memory SQLite database is opened. A failed measurement is included in
the JSON report and causes a nonzero exit; no expected value replaces a reading.
"""
from importlib import metadata
from pathlib import Path
import hashlib
import json
import platform
import re
import subprocess
import sys
import sysconfig


BASE = Path('/opt/ci-inputs')
ALLOWED_TOOLING = {'pip', 'setuptools'}


def canonical(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def inspect(mode, report):
    observed = report['measurements']

    def measure(name, operation):
        try:
            value = operation()
        except Exception as error:
            report['errors'][name] = {
                'type': type(error).__name__, 'detail': str(error),
            }
            value = None
        observed[name] = value
        return value

    lock = measure('input_lock', lambda: json.loads((BASE / 'inputs.lock.json').read_text()))
    # The report needs the lock's digest, not a duplicate of all download records.
    observed.pop('input_lock', None)
    measure('input_lock_sha256', lambda: hashlib.sha256((BASE / 'inputs.lock.json').read_bytes()).hexdigest())
    if not isinstance(lock, dict) or mode not in ('prod', 'pr4'):
        report['checks']['valid_input'] = False
        return report

    try:
        expected = lock['expected_prod']
        runtime_names = lock['prod_runtime' if mode == 'prod' else 'pr4_runtime']
        test_names = lock['test_dependencies'] if mode == 'pr4' else []
        wheel_versions = {canonical(w['name']): w['version'] for w in lock['wheels']}
        required_names = [canonical(name) for name in runtime_names + test_names]
        required = {name: wheel_versions[name] for name in required_names}
        valid_input = (
            lock['schema'] == 1 and lock['platform'] == 'linux/amd64'
            and len(wheel_versions) == len(lock['wheels'])
            and len(required) == len(required_names)
            and len(runtime_names) == (13 if mode == 'prod' else 10)
            and len(test_names) == (0 if mode == 'prod' else 5)
            and all(wheel_versions[canonical(name)] == expected['packages'][name]
                    for name in runtime_names)
            and not (set(required) & ALLOWED_TOOLING)
        )
    except (KeyError, TypeError, ValueError) as error:
        report['errors']['input_structure'] = {'type': type(error).__name__, 'detail': str(error)}
        report['checks']['valid_input'] = False
        return report
    report['checks']['valid_input'] = valid_input

    measure('python', lambda: {
        'executable': sys.executable, 'base_executable': sys._base_executable,
        'prefix': sys.prefix, 'base_prefix': sys.base_prefix,
        'version': sys.version, 'version_info': list(sys.version_info),
        'implementation': sys.implementation.name,
        'cache_tag': sys.implementation.cache_tag,
        'compiler': platform.python_compiler(), 'build': list(platform.python_build()),
        'config': {key: sysconfig.get_config_var(key) for key in expected['python']['config']},
    })
    measure('os', lambda: {key: platform.freedesktop_os_release().get(key)
                          for key in ('ID', 'VERSION_ID')})
    measure('machine', platform.machine)
    measure('kernel', platform.release)

    connections = []
    blocked_connections = []

    def memory_only(event, args):
        if event == 'sqlite3.connect':
            if args[0] != ':memory:':
                blocked_connections.append(True)
                raise RuntimeError('Only an in-memory SQLite connection is permitted')
            connections.append(':memory:')

    sys.addaudithook(memory_only)

    def sqlite_reading():
        import sqlite3
        import _sqlite3
        with sqlite3.connect(':memory:') as conn:
            version, source = conn.execute('SELECT sqlite_version(), sqlite_source_id()').fetchone()
            options = sorted(row[0] for row in conn.execute('PRAGMA compile_options'))
        maps = set()
        for row in Path('/proc/self/maps').read_text().splitlines():
            fields = row.split(maxsplit=5)
            if len(fields) == 6 and ('/libsqlite3.so' in fields[5] or '/_sqlite3.' in fields[5]):
                maps.add(fields[5])
        return {'version': version, 'source_id': source, 'compile_options': options,
                'extension': _sqlite3.__file__, 'loaded_paths': sorted(maps)}

    sql = measure('sqlite', sqlite_reading)
    observed['sqlite_connections'] = connections
    observed['blocked_sqlite_connections'] = len(blocked_connections)
    hashes = {}
    paths = [sys._base_executable, '/opt/maison-prod/sqlite-lib/libsqlite3.so.0']
    if sql is not None:
        paths.append(sql['extension'])
    for path in paths:
        hashes[path] = measure('file_sha256:' + path,
                               lambda path=path: hashlib.sha256(Path(path).read_bytes()).hexdigest())
        observed.pop('file_sha256:' + path, None)
    observed['sha256'] = hashes
    source = BASE / lock['sqlite']['file']
    source_sha256 = measure('sqlite_source_sha256', lambda: hashlib.sha256(source.read_bytes()).hexdigest())
    source_sha3 = measure('sqlite_source_sha3_256', lambda: hashlib.sha3_256(source.read_bytes()).hexdigest())

    def os_packages():
        result = subprocess.run(
            ['dpkg-query', '-W', '-f=${binary:Package}\t${Version}\n',
             *sorted(expected['os_packages'])],
            check=True, capture_output=True, text=True, timeout=15,
        )
        return dict(line.split('\t', 1) for line in result.stdout.splitlines())

    measure('os_packages', os_packages)

    def all_apt_pins():
        result = subprocess.run(
            ['dpkg-query', '-W', '-f=${Package}\t${Version}\n',
             *sorted(lock['apt_packages'])],
            check=True, capture_output=True, text=True, timeout=15,
        )
        return dict(line.split('\t', 1) for line in result.stdout.splitlines())

    measure('apt_packages', all_apt_pins)

    def distributions():
        result = [{'name': dist.metadata['Name'], 'version': dist.version}
                  for dist in metadata.distributions()]
        return sorted(result, key=lambda row: canonical(row['name']))

    rows = measure('installed_distributions', distributions)
    installed = {}
    duplicates = []
    for row in rows or []:
        name = canonical(row['name'])
        if name in installed:
            duplicates.append(name)
        installed[name] = row['version']
    observed['required_dependencies'] = required
    observed['missing_dependencies'] = sorted(set(required) - set(installed))
    observed['unexpected_dependencies'] = sorted(set(installed) - set(required) - ALLOWED_TOOLING)
    observed['duplicate_distributions'] = sorted(set(duplicates))
    py = observed['python'] or {}
    runtime_keys = [canonical(name) for name in runtime_names]
    test_keys = [canonical(name) for name in test_names]
    checks = report['checks']
    checks.update({
        'ubuntu_release': observed['os'] == {'ID': 'ubuntu', 'VERSION_ID': '24.04'},
        'architecture': observed['machine'] == 'x86_64',
        'python_full_build': all(py.get(key) == expected['python'][key] for key in (
            'version', 'version_info', 'implementation', 'cache_tag', 'compiler', 'build',
            'base_executable', 'base_prefix')),
        'python_config_abi': py.get('config') == expected['python']['config'],
        'python_sqlite_binary_hashes': hashes == expected['hashes'],
        'sqlite_version': sql is not None and sql['version'] == expected['sqlite']['version'],
        'sqlite_source_id': sql is not None and sql['source_id'] == expected['sqlite']['source_id'],
        'sqlite_all_compile_options': sql is not None and sql['compile_options'] == expected['sqlite']['compile_options'],
        'loaded_sqlite_paths': sql is not None and sql['loaded_paths'] == expected['sqlite']['loaded_paths'],
        'ubuntu_runtime_packages': observed['os_packages'] == expected['os_packages'],
        'all_ubuntu_package_pins': observed['apt_packages'] == lock['apt_packages'],
        'sqlite_preserved_source': source_sha256 == lock['sqlite']['sha256'] and source_sha3 == lock['sqlite']['sha3_256'],
        'memory_database_only': connections == [':memory:'] and not blocked_connections,
        'branch_runtime_dependencies': all(installed.get(name) == required[name] for name in runtime_keys),
        'test_dependencies': all(installed.get(name) == required[name] for name in test_keys),
        'dependency_scope': rows is not None and not observed['missing_dependencies'] and not observed['unexpected_dependencies'],
        'unique_distributions': not duplicates,
        'runtime_separation': py.get('prefix') != py.get('base_prefix') and (
            py.get('prefix') == expected['python']['prefix'] if mode == 'prod'
            else py.get('prefix') != expected['python']['prefix']),
    })
    return report


def main():
    mode = sys.argv[1] if len(sys.argv) == 2 else None
    report = {'mode': mode, 'checks': {}, 'errors': {}, 'measurements': {}}
    try:
        inspect(mode, report)
    except Exception as error:
        # Input-format errors also fail closed without suppressing the JSON result.
        report['checks']['probe_completed'] = False
        report['errors']['probe'] = {'type': type(error).__name__, 'detail': str(error)}
    report['failed_checks'] = [name for name, passed in report['checks'].items() if not passed]
    report['passed'] = bool(report['checks']) and not report['failed_checks'] and not report['errors']
    print(json.dumps(report, sort_keys=True))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
