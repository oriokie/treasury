from django import forms
from django.template.loader import render_to_string
from django.test import SimpleTestCase


class ExampleForm(forms.Form):
    reference = forms.CharField(help_text="Use your receipt number.")
    code = forms.CharField(widget=forms.HiddenInput)

    def clean(self):
        raise forms.ValidationError("Review this receipt.")


class ComponentTests(SimpleTestCase):
    def test_feedback_retains_django_descriptions_and_non_field_errors(self):
        form = ExampleForm({"reference": "", "code": "demo"})
        html = render_to_string("partials/form_fields.html", {"form": form})
        self.assertIn("Review this receipt.", html)
        self.assertIn('role="alert"', html)
        self.assertIn('id="id_reference_helptext"', html)
        self.assertIn('id="id_reference_error"', html)
        self.assertIn('aria-invalid="true"', html)
        self.assertIn('type="hidden"', html)
        self.assertNotIn('for="id_code"', html)

    def test_empty_action_needs_both_text_and_destination(self):
        html = render_to_string("ui/empty.html", {"action": "New"})
        self.assertNotIn("<a ", html)
        html = render_to_string("ui/empty.html", {"action": "New", "href": "/new/"})
        self.assertIn('href="/new/"', html)
