"""SQL expression used by record visibility and search on SQLite and PostgreSQL."""
from django.db.models import Func, TextField
from django.db.models.fields.json import compile_json_path


class JSONTextValue(Func):
    """Extract a top-level JSON string. Arrays, objects, numbers and null stay absent."""
    output_field = TextField()

    def __init__(self, field, key):
        self.key = key
        super().__init__(field)

    def as_sqlite(self, compiler, connection, **extra):
        field, params = compiler.compile(self.source_expressions[0])
        path = compile_json_path([self.key])
        return (f"(CASE WHEN JSON_TYPE({field}, %s) = 'text' THEN JSON_EXTRACT({field}, %s) END)",
                (*params, path, *params, path))

    def as_postgresql(self, compiler, connection, **extra):
        field, params = compiler.compile(self.source_expressions[0])
        return (f"(CASE WHEN jsonb_typeof({field} -> %s) = 'string' THEN {field} ->> %s END)",
                (*params, self.key, *params, self.key))
