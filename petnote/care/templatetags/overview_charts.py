"""Django bindings for the chart data shared with the versioned statistics API."""
from django import template

from care.presentation.plain_overview import overview_text
from care.reporting.overview_charts import overview_focus, source_charts

register = template.Library()
register.simple_tag(overview_focus)
register.simple_tag(source_charts)
register.simple_tag(overview_text)
