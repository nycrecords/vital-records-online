# Vital Records Online

Vital Records Online.

## Docker Quickstart

This app can be run completely using `Docker` and `docker-compose`. **Using Docker is recommended, as it guarantees the application is run using compatible versions of Python and Node**.

There are three main services:

To run the development version of the app

```bash
docker-compose up flask-dev
```

To run the production version of the app

```bash
docker-compose up flask-prod
```

The list of `environment:` variables in the `docker-compose.yml` file takes precedence over any variables specified in `.env`.

To run any commands using the `Flask CLI`

```bash
docker-compose run --rm manage <<COMMAND>>
```

Therefore, to initialize a database you would run

```bash
docker-compose run --rm manage db init
docker-compose run --rm manage db migrate
docker-compose run --rm manage db upgrade
```

A docker volume `node-modules` is created to store NPM packages and is reused across the dev and prod versions of the application. For the purposes of DB testing with `sqlite`, the file `dev.db` is mounted to all containers. This volume mount should be removed from `docker-compose.yml` if a production DB server is used.

### Running locally

Run the following commands to bootstrap your environment if you are unable to run the application using Docker

```bash
cd vro
pip install -r requirements/dev.txt
npm install
npm run-script build
npm start  # run the webpack dev server and flask server using concurrently
```

You will see a pretty welcome screen.

#### Database Initialization (locally)

Once you have installed your DBMS, run the following to create your app's
database tables and perform the initial migration

```bash
flask db init
flask db migrate
flask db upgrade
```

## Deployment

When using Docker, reasonable production defaults are set in `docker-compose.yml`

```text
FLASK_ENV=production
FLASK_DEBUG=0
```

Therefore, starting the app in "production" mode is as simple as

```bash
docker-compose up flask-prod
```

If running without Docker

```bash
export FLASK_ENV=production
export FLASK_DEBUG=0
export DATABASE_URL="<YOUR DATABASE URL>"
npm run build   # build assets with webpack
flask run       # start the flask server
```

## Browse Pagination

The Browse All page lets users reach every page of a result set, including result sets with millions of records.

Every document in the Elasticsearch index has a unique integer `seq` field that reflects the browse order
(certificate type, year, last name, borough, id) and the index is sorted on `seq`. Browse results are always ordered by `seq`.

- Pages whose results fall within the first `BROWSE_MAX_RESULT_WINDOW` hits are fetched with a regular `from`/`size` query.
- Deeper pages are located with `count` queries (`filters AND seq < value`) that search for a `seq` value just before the
  requested page. The page is then fetched with `filters AND seq >= value`. Resolved positions are cached, and nearby pages
  share the same cached position, so paging forward or backward from a deep page is cheap.

**A reindex is required** after deploying this change so that every document has a `seq` value:

```bash
docker-compose run --rm manage es-recreate
flask es-recreate # If running locally without Docker
```

Resolved page positions are cached in each app process for `BROWSE_CACHE_TIMEOUT` seconds, so restart the app (or wait for
the timeout) after reindexing.

Optional settings (environment variables):

| Variable | Default | Description |
| --- | --- | --- |
| `BROWSE_PAGE_SIZE` | `100` | Number of records per page. Changing it changes which records a saved `?page=N` URL points to. |
| `BROWSE_MAX_RESULT_WINDOW` | `10000` | Largest `from + size` used in a query. Must not exceed the index's `index.max_result_window` (10,000 by default). |
| `BROWSE_CACHE_TIMEOUT` | `3600` | Seconds to cache resolved positions of deep pages. |
| `BROWSE_ES_TIMEOUT` | `20` | Seconds to wait for each Elasticsearch request made by Browse All. Keep it below gunicorn's 120s timeout. |

If Elasticsearch fails, times out, or rejects a request (connection errors, timeouts, 429, 5xx), Browse All returns a
`503` page with a `Retry-After: 5` header instead of a 500. A missing `seq` value (no reindex) still surfaces as a 500.

Pagination links use `rel="nofollow"`, and `/robots.txt` disallows paginated URLs (`Disallow: /*page=`) so crawlers
do not walk every page. `/browse-all` itself is not blocked.

## Shell

To open the interactive shell, run

```bash
docker-compose run --rm manage db shell
flask shell # If running locally without Docker
```

By default, you will have access to the flask `app`.

## Running Tests/Linter

To run all tests, run

```bash
docker-compose run --rm manage test
flask test # If running locally without Docker
```

To run the linter, run

```bash
docker-compose run --rm manage lint
flask lint # If running locally without Docker
```

The `lint` command will attempt to fix any linting/style errors in the code. If you only want to know if the code will pass CI and do not wish for the linter to make changes, add the `--check` argument.

## Migrations

Whenever a database migration needs to be made. Run the following commands

```bash
docker-compose run --rm manage db migrate
flask db migrate # If running locally without Docker
```

This will generate a new migration script. Then run

```bash
docker-compose run --rm manage db upgrade
flask db upgrade # If running locally without Docker
```

To apply the migration.

For a full migration command reference, run `docker-compose run --rm manage db --help`.

If you will deploy your application remotely (e.g on Heroku) you should add the `migrations` folder to version control.
You can do this after `flask db migrate` by running the following commands

```bash
git add migrations/*
git commit -m "Add migrations"
```

Make sure folder `migrations/versions` is not empty.

## Asset Management

Files placed inside the `assets` directory and its subdirectories
(excluding `js` and `css`) will be copied by webpack's
`file-loader` into the `static/build` directory. In production, the plugin
`Flask-Static-Digest` zips the webpack content and tags them with a MD5 hash.
As a result, you must use the `static_url_for` function when including static content,
as it resolves the correct file name, including the MD5 hash.
For example

```html
<link rel="shortcut icon" href="{{static_url_for('static', filename='build/img/favicon.ico') }}">
```

If all of your static files are managed this way, then their filenames will change whenever their
contents do, and you can ask Flask to tell web browsers that they
should cache all your assets forever by including the following line
in ``.env``:

```text
SEND_FILE_MAX_AGE_DEFAULT=31556926  # one year
```
