"""Django bindings for the chart data shared with the versioned statistics API."""
from django import template

from care.reporting.overview_charts import overview_focus, source_charts

register = template.Library()
register.simple_tag(overview_focus)
register.simple_tag(source_charts)
