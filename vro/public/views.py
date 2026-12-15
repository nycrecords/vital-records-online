# -*- coding: utf-8 -*-
"""Public section, including homepage and signup."""
from datetime import datetime, timedelta
from urllib.parse import urlencode

from azure.storage.blob import generate_blob_sas, BlobSasPermissions
from elasticsearch.exceptions import TransportError
from elasticsearch_dsl import Q
from flask import (
    abort,
    Blueprint,
    current_app,
    make_response,
    render_template,
    redirect,
    request,
    url_for
)
from sqlalchemy.exc import DataError
from sqlalchemy.orm.exc import NoResultFound

from vro.constants import (
    certificate_types,
    counties
)
from vro.extensions import cache, es
from vro.models import Certificate
from vro.search.pagination import (
    BrowsePaginator,
    clamp_page,
    DEFAULT_CACHE_TIMEOUT,
    DEFAULT_MAX_RESULT_WINDOW,
    DEFAULT_PAGE_SIZE,
    get_page_window
)
from vro.public.forms import (
    BrowseAllForm,
    SearchByNumberForm,
    SearchByNameForm
)
from vro.services import get_certificate_count, get_year_range

blueprint = Blueprint("public", __name__, static_folder="../static")


@blueprint.route("/", methods=["GET"])
@cache.cached()
def index():
    """
    Homepage for Vital Records Online

    :return: Template for the homepage
    """
    # Initialize forms
    browse_all_form = BrowseAllForm()
    search_by_number_form = SearchByNumberForm()
    search_by_name_form = SearchByNameForm()

    # Get default year range
    cached_year_range = get_year_range()

    # Calculate digitization progress
    count = get_certificate_count()
    digitization_percentage = round(count / 13300000 * 100)

    return render_template("public/index.html",
                           browse_all_form=browse_all_form,
                           search_by_number_form=search_by_number_form,
                           search_by_name_form=search_by_name_form,
                           year_range_min=cached_year_range.year_min,
                           year_range_max=cached_year_range.year_max,
                           digitized=format(count, ",d"),
                           digitization_percentage=digitization_percentage)


@blueprint.route("/browse-all", methods=["GET"])
def browse_all():
    """
    This view function handles GET requests for the Browse All page.
    A query is made for the initial page of certificates shown.

    :return: Template for the browse all page and a list of certificates to display.
             Redirect to public.view_certificate if only one certificate is returned.
    """
    # Get default year range/values
    cached_year_range = get_year_range()
    default_year_range_value = "{} - {}".format(cached_year_range.year_min, cached_year_range.year_max)

    form = BrowseAllForm()
    page_size = current_app.config.get("BROWSE_PAGE_SIZE", DEFAULT_PAGE_SIZE)
    index = current_app.config["ELASTICSEARCH_INDEX"]

    q_list = []
    for key, value in [
        ("cert_type", request.args.get("certificate_type", "")),
        ("number", request.args.get("number", "").lstrip("0")),
        ("county", request.args.get("county", "")),
        ("year", request.args.get("year", "")),
        ("year_range", request.args.get("year_range", "")),
        ("first_name", request.args.get("first_name", "")),
        ("last_name", request.args.get("last_name", ""))
    ]:
        if value:
            if key == "year_range":
                year_range = [int(year) for year in value.split() if year.isdigit()]
                q_list.append(Q("range", year={"gte": year_range[0], "lte": year_range[1]}))
            elif key in ["first_name", "last_name"]:
                q_list.append(Q("multi_match", query=value.capitalize(), fields=[key, "spouse_"+key]))
            # Marriage certificates and marriage licenses are considered the same record type to the user
            elif key == "cert_type" and value == "marriage":
                q_list.append(Q("terms", cert_type=[certificate_types.MARRIAGE, certificate_types.MARRIAGE_LICENSE]))
            else:
                q_list.append(Q("match", **{key: value}))
    # Results are ordered by "seq" (browse order), so relevance scoring is not needed.
    q = Q("bool", filter=q_list)

    request_timeout = current_app.config.get("BROWSE_ES_TIMEOUT")
    try:
        # Call Elasticsearch count API to get number of documents matching query
        count = es.count(index=index, body={"query": q.to_dict()}, request_timeout=request_timeout)["count"]

        # Invalid or out of range page numbers are clamped to the first/last page
        page = clamp_page(request.args.get("page", 1, type=int), count, page_size)

        paginator = BrowsePaginator(
            es, index, q, count,
            page_size=page_size,
            max_result_window=current_app.config.get("BROWSE_MAX_RESULT_WINDOW", DEFAULT_MAX_RESULT_WINDOW),
            cache_timeout=current_app.config.get("BROWSE_CACHE_TIMEOUT", DEFAULT_CACHE_TIMEOUT),
            request_timeout=request_timeout,
        )
        res = paginator.get_page(page) if count else []
    except TransportError:
        # Connection errors, timeouts, 429 and 5xx from Elasticsearch
        current_app.logger.exception("Elasticsearch request failed while browsing")
        response = make_response(render_template("503.html"), 503)
        response.headers["Retry-After"] = "5"
        return response

    # If only one certificate is returned, go directly to the view certificate page
    if count == 1:
        return redirect(url_for("public.view_certificate", certificate_id=res[0].id))

    # Set form data from previous form submissions
    form.certificate_type.data = request.args.get("certificate_type", "")
    form.county.data = request.args.get("county", "")
    form.year_range.data = request.args.get("year_range", "")
    form.year.data = request.args.get("year", "")
    form.number.data = request.args.get("number", "")
    form.last_name.data = request.args.get("last_name", "")
    form.first_name.data = request.args.get("first_name", "")

    # Handle filter labels and URLs
    remove_filters = {}
    current_args = request.args.to_dict()
    for key, value in request.args.items():
        if key != "page" and value:
            if not (key == "year_range" and value == default_year_range_value):
                # Handle filter label
                if key == "certificate_type":
                    value = certificate_types.CERTIFICATE_TYPE_VALUES.get(value)
                elif key == "county":
                    value = counties.COUNTY_VALUES.get(value)
                elif key == "number":
                    value = "Certificate Number: {}".format(value)
                elif key == "first_name":
                    value = "First Name: {}".format(value)
                elif key == "last_name":
                    value = "Last Name: {}".format(value)

                # Handle new URL
                current_args.pop(key)
                new_url = "{}?{}".format(request.base_url, urlencode(current_args))

                remove_filters[key] = (value, new_url)
        current_args = request.args.to_dict()

    # Pagination links keep the current filters and only change the page number
    page_args = {key: value for key, value in request.args.items() if key != "page"}
    last_page = paginator.last_page

    def page_url(page_number):
        return url_for("public.browse_all", **page_args, page=page_number)

    pagination = {
        "page": page,
        "last_page": last_page,
        "pages": get_page_window(page, last_page),
        "first_result": format((page - 1) * page_size + 1 if count else 0, ",d"),
        "last_result": format(min(page * page_size, count), ",d"),
        "total": format(count, ",d"),
        "page_url": page_url,
        "args": page_args,
    }

    return render_template("public/browse_all.html",
                           form=form,
                           year_range_min=cached_year_range.year_min,
                           year_range_max=cached_year_range.year_max,
                           year_min_value=year_range[0] if request.args.get("year_range", "") else cached_year_range.year_min,
                           year_max_value=year_range[1] if request.args.get("year_range", "") else cached_year_range.year_max,
                           certificates=res,
                           pagination=pagination,
                           num_results=format(count, ",d"),
                           remove_filters=remove_filters,
                           certificate_types=certificate_types)


@blueprint.route("/robots.txt", methods=["GET"])
def robots_txt():
    """Keep crawlers off paginated browse URLs; each page costs Elasticsearch work."""
    return current_app.response_class("User-agent: *\nDisallow: /*page=\n", mimetype="text/plain")


@blueprint.route("/view/<certificate_id>", methods=["GET"])
def view_certificate(certificate_id):
    """
    This view function handles GET requests for the view certificate page.
    Query for certificate based on certificate id.
    Generate SAS token using the Azure Blob Storage SDK.
    Generate blob URL to be used as the source for the PDF viewer.

    :return: Template for view certificate page.
    """
    try:
        # Query for certificate
        certificate = Certificate.query.filter(Certificate.id==certificate_id, Certificate.filename.isnot(None)).one()

        # Generate SAS token
        sas_token = generate_blob_sas(account_name=current_app.config['AZURE_STORAGE_ACCOUNT_NAME'],
                                      account_key=current_app.config['AZURE_STORAGE_ACCOUNT_KEY'],
                                      container_name=current_app.config['AZURE_CONTAINER_NAME'],
                                      blob_name=certificate.blob_name,
                                      permission=BlobSasPermissions(read=True),
                                      expiry=datetime.utcnow() + timedelta(hours=1))

        # Generate blob URL
        url = "https://{0}.blob.core.windows.net/{1}/{2}?{3}".format(current_app.config['AZURE_STORAGE_ACCOUNT_NAME'],
                                                                     current_app.config['AZURE_CONTAINER_NAME'],
                                                                     certificate.blob_name,
                                                                     sas_token)
    except NoResultFound:
        return abort(404)
    except DataError:
        return abort(404)
    return render_template("public/view_certificate.html",
                           certificate=certificate,
                           certificate_types=certificate_types,
                           counties=counties,
                           url=url)


@blueprint.route("/search", methods=["GET"])
def search():
    """
    This view function handles GET requests for the search page.
    The search page handles two search forms, search by number and search by names.
    Form submissions are redirected to public.browse_all afterwards.

    :return: Template for search page.
    """
    # Initialize search forms
    search_by_number_form = SearchByNumberForm()
    search_by_name_form = SearchByNameForm()

    # Get default year range
    cached_year_range = get_year_range()

    return render_template("public/search.html",
                           search_by_number_form=search_by_number_form,
                           search_by_name_form=search_by_name_form,
                           year_range_min=cached_year_range.year_min)


@blueprint.route("/digital-vital-records", methods=["GET"])
def digital_vital_records():
    """
    Digital Vital Records page
    """
    return render_template("public/digital_vital_records.html")


@blueprint.route("/about", methods=["GET"])
@cache.cached()
def about():
    """About page."""
    # Calculate digitization progress
    count = get_certificate_count()
    digitization_percentage = round(count / 13300000 * 100)
    return render_template("public/about.html",
                           digitized=format(count, ",d"),
                           digitization_percentage=digitization_percentage)


@blueprint.route("/faq", methods=["GET"])
def faq():
    """
    FAQ page
    """
    return render_template("public/faq.html")


@blueprint.route("/1949-death-index", methods=["GET"])
def death_index_1949():
    """
    1949 Death Index page
    """
    return render_template("public/1949_death_index.html")


@blueprint.route("/1950-death-index", methods=["GET"])
def death_index_1950():
    """
    1950 Death Index page
    """
    return render_template("public/1950_death_index.html")