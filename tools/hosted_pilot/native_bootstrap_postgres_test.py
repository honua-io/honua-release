"""Actual SQL role grants and atomic rollback; local TLS fixture, not qualification."""
import sys
from pathlib import Path
from uuid import uuid4
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from fixture_provisioner_postgres_test import tls_fixture, fixture_db, postgres
from test_agent_e2e_studio_database import SCHEMA
from agent_e2e_pack import PackError
import fixture_provisioner as provisioner
import native_bootstrap as bootstrap


def prepare(tls_fixture):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    database, dsn = tls_fixture
    with psycopg.connect(dsn) as connection:
        connection.execute(SCHEMA)
    settings = conninfo_to_dict(dsn)
    config = {'database': database.config['database'], 'appRole': 'postgres', 'databaseHost': settings['host'],
        'cleanupRole': 'native_cleanup_'+uuid4().hex[:12], 'observerRole': 'native_observer_'+uuid4().hex[:12]}
    credentials = {kind: make_conninfo(**dict(settings, user=config[kind+'Role'], password='p'*48, sslmode='verify-full')) for kind in ('cleanup', 'observer')}
    return config, credentials


def test_actual_native_roles_are_nonadmin_observer_readonly_and_cleanup_can_lock_and_delete(tls_fixture):
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    config, credentials = prepare(tls_fixture)
    with psycopg.connect(tls_fixture[1], sslmode='require', autocommit=True, row_factory=dict_row) as connection:
        result = bootstrap.sql_identities(connection, config, credentials, guard=lambda: None)
    assert result['qualification'] is False and result['nativeTables']
    for kind in ('cleanup', 'observer'):
        settings = conninfo_to_dict(credentials[kind]); settings['sslmode'] = 'require'
        with psycopg.connect(make_conninfo(**settings), row_factory=dict_row) as connection:
            flags = connection.execute('SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls FROM pg_roles WHERE rolname=current_user').fetchone()
            assert not any(flags.values())
            connection.execute('SELECT * FROM honua.studio_content_items').fetchall()
            if kind == 'observer':
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    connection.execute('DELETE FROM honua.studio_content_items')
            else:
                connection.execute('LOCK TABLE honua.content_publication_versions IN SHARE ROW EXCLUSIVE MODE')
                connection.execute('DELETE FROM honua.studio_content_items')


def test_lost_native_fence_before_commit_rolls_back_both_new_roles_and_grants(tls_fixture):
    import psycopg
    from psycopg.rows import dict_row
    config, credentials = prepare(tls_fixture)
    calls = []
    def guard():
        calls.append(True)
        if len(calls) == 2:
            raise PackError('native controller fence lost')
    with psycopg.connect(tls_fixture[1], sslmode='require', autocommit=True, row_factory=dict_row) as connection:
        with pytest.raises(PackError, match='fence lost'):
            bootstrap.sql_identities(connection, config, credentials, guard=guard)
        assert connection.execute('SELECT rolname FROM pg_roles WHERE rolname=ANY(%s)', ([config['cleanupRole'], config['observerRole']],)).fetchall() == []


def test_existing_native_sql_role_is_never_reset_or_regranted(tls_fixture):
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row
    config, credentials = prepare(tls_fixture)
    with psycopg.connect(tls_fixture[1], sslmode='require', autocommit=True, row_factory=dict_row) as connection:
        connection.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(config['cleanupRole'])))
        with pytest.raises(PackError, match='existing SQL roles'):
            bootstrap.sql_identities(connection, config, credentials, guard=lambda: None)
        assert connection.execute('SELECT rolcanlogin FROM pg_roles WHERE rolname=%s', (config['cleanupRole'],)).fetchone() == {'rolcanlogin': False}
        assert connection.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (config['observerRole'],)).fetchone() is None


def test_non_superuser_createrole_bootstraps_identities_and_transfers_ownership(tls_fixture):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from psycopg.rows import dict_row
    database, dsn = tls_fixture
    config, credentials = prepare(tls_fixture)
    app_role = 'native_app_' + uuid4().hex[:12]
    password = 'local-app-only'
    config['appRole'] = app_role
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as admin:
        admin.execute(sql.SQL(
            'CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB CREATEROLE NOREPLICATION NOBYPASSRLS'
        ).format(sql.Identifier(app_role), sql.Literal(password)))
        admin.execute(sql.SQL('ALTER DATABASE {} OWNER TO {}').format(
            sql.Identifier(config['database']), sql.Identifier(app_role)))
        for schema_name in ('honua', 'honua_data'):
            admin.execute(sql.SQL('ALTER SCHEMA {} OWNER TO {}').format(
                sql.Identifier(schema_name), sql.Identifier(app_role)))
        for row in admin.execute(
            "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname IN ('honua', 'honua_data') AND c.relkind = 'r'"
        ).fetchall():
            admin.execute(sql.SQL('ALTER TABLE {} OWNER TO {}').format(
                sql.Identifier(row['nspname'], row['relname']), sql.Identifier(app_role)))
    settings = conninfo_to_dict(dsn)
    app_dsn = make_conninfo(**dict(settings, user=app_role, password=password, sslmode='require'))
    with psycopg.connect(app_dsn, autocommit=True, row_factory=dict_row) as connection:
        flags = connection.execute(
            'SELECT rolsuper, rolcreaterole FROM pg_roles WHERE rolname = current_user'
        ).fetchone()
        assert flags == {'rolsuper': False, 'rolcreaterole': True}
        bootstrap.sql_identities(connection, config, credentials, guard=lambda: None)
        names = ['owned_fixture_' + str(index) for index in range(3)]
        for name in names:
            connection.execute(sql.SQL('CREATE TABLE {} (id int)').format(sql.Identifier('honua_data', name)))
        rows = connection.execute(
            "SELECT c.oid::bigint AS oid, n.nspname AS schema, c.relname AS name, pg_get_userbyid(c.relowner) AS owner "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'honua_data' AND c.relname = ANY(%s) ORDER BY c.oid",
            (names,),
        ).fetchall()
        db_identity = connection.execute('''SELECT current_database() AS database,
            (SELECT oid::bigint FROM pg_database WHERE datname = current_database()) AS "databaseOid",
            inet_server_addr()::text AS "serverAddress", inet_server_port() AS "serverPort"''').fetchone()
        request = {
            'schemaVersion': 1, 'candidateKey': database.config['candidateKey'], 'database': db_identity,
            'expectedCleanupRole': config['cleanupRole'], 'tables': rows,
        }
        result = provisioner.transfer(connection, request, authorize=lambda: None)
        assert result == [table | {'owner': config['cleanupRole']} for table in rows]
        for name in names:
            connection.execute(sql.SQL('SELECT * FROM {}').format(sql.Identifier('honua_data', name))).fetchall()
