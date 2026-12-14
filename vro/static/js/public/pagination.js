"use strict";

// Validates the "Go to page" form on the Browse All page before it is submitted.
$(document).ready(function () {
    let $form = $("#go-to-page-form");
    if (!$form.length) {
        return;
    }
    let $input = $("#go-to-page");
    let $error = $("#go-to-page-error");
    let lastPage = parseInt($input.attr("max"), 10);

    function validate() {
        let raw = $.trim($input.val());
        let page = Number(raw);
        let message = "";
        if (raw === "" || !Number.isInteger(page) || page < 1 || page > lastPage) {
            message = "Enter a page number from 1 to " + lastPage.toLocaleString("en-US") + ".";
        }
        $input[0].setCustomValidity(message);
        $input.attr("aria-invalid", message ? "true" : "false");
        $error.text(message);
        return !message;
    }

    $input.on("input", function () {
        if ($error.text()) {
            validate();
        }
    });

    $form.on("submit", function (e) {
        if (!validate()) {
            e.preventDefault();
            $input.focus();
            return;
        }
        // Normalize values such as "1e3" or "007" so the server receives a plain integer.
        $input.val(Number($.trim($input.val())));
    });
});
