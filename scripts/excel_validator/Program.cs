using DocumentFormat.OpenXml;
using DocumentFormat.OpenXml.Packaging;
using DocumentFormat.OpenXml.Validation;

if (args.Length == 0)
{
    Console.Error.WriteLine("Usage: ExcelValidator <file.xlsx> [...]");
    return 2;
}

var validator = new OpenXmlValidator(FileFormatVersions.Microsoft365);
var failed = false;

foreach (var path in args)
{
    try
    {
        using var document = SpreadsheetDocument.Open(path, isEditable: false);
        foreach (var error in validator.Validate(document))
        {
            Console.WriteLine($"{path}\t{error.Part?.Uri}\t{error.Description}");
            failed = true;
        }
    }
    catch (Exception ex)
    {
        var message = ex.Message.Replace("\r", " ").Replace("\n", " ");
        Console.WriteLine($"{path}\t<open>\t{message}");
        failed = true;
    }
}

return failed ? 1 : 0;
