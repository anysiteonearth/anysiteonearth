CREATE ROLE dbcheck_login LOGIN NOINHERIT;
CREATE ROLE check_denied;
GRANT check_denied TO dbcheck_login;
CREATE ROLE anysite_app_rw;
GRANT anysite_app_rw TO dbcheck_login;
