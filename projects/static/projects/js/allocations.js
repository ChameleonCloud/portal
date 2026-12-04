'use strict';
(function( window, $, undefined ) {
    $('button[name="allocation-display-toggle"]').on('click', function(e) {
      e.preventDefault();
      $('.allocation-inactive, .allocation-rejected').toggle();
    });
    
    $('#icon_show_edit,#btn_cancel').on('click', function(e) {
        $('#project_nickname').toggleClass('hidden');
        $('#icon_show_edit').toggleClass('hidden');
        $('#project_edit_form').toggleClass('hidden');
      });

    $('#icon_show_type_edit,#btn_type_cancel').on('click', function(e) {
        $('#project_tag').toggleClass('hidden');
        $('#icon_show_type_edit').toggleClass('hidden');
        $('#project_tag_edit_form').toggleClass('hidden');
      });
      
    $('#icon_show_pi_edit,#btn_pi_cancel').on('click', function(e) {
        $('#project_pi').toggleClass('hidden');
        $('#icon_show_pi_edit').toggleClass('hidden');
        $('#project_pi_edit_form').toggleClass('hidden');
      });

})( this, $ );
