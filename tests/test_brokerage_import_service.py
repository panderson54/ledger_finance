"""Unit tests for brokerage-import upload parsing (service.parse_upload)."""
from app.brokerage_import import parse_upload


class TestParseUpload:
    def test_csv(self):
        csv = b'Account Name,Account Number,Symbol,Quantity,Current Value\nIRA,X1234,VTI,1,10\n'
        assert parse_upload(csv, 'positions.CSV').accounts[0].positions[0].ticker == 'VTI'

    def test_non_utf8_csv_is_an_error(self):
        assert parse_upload(b'\xff\xfe\x00bad', 'positions.csv').errors

    def test_unsupported_extension(self):
        assert parse_upload(b'hello', 'notes.txt').errors

    def test_unreadable_pdf_is_an_error_not_an_exception(self):
        assert parse_upload(b'not a pdf', 'statement.pdf').errors
