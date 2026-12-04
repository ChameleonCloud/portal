'use strict';
(function ($) {
  $('.usage-table [data-toggle="tooltip"]').tooltip({ container: 'body' });
  $('.usage-table').on('click', '[data-usage-toggle]', function (event) {
    event.preventDefault();
    var $toggle = $(this);
    var state = $toggle.data('usage-toggle');
    var $target = $toggle.closest($toggle.data('usage-target')).toggleClass(state);
    $toggle.attr('aria-expanded', $target.hasClass(state));
  });
})($);
