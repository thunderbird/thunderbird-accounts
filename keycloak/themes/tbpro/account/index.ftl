<!DOCTYPE html>
<html lang="${locale!'en'}">
  <head>
    <meta http-equiv="refresh" content="0; url=${properties.tbproHomeUrl}" />
    <title></title>
  </head>
  <body>
    <p>${msg("accountsRedirectHelp")}</p>
    <a id="accounts" href="${properties.tbproHomeUrl}" target="_blank">${properties.tbproHomeUrl}</a>
    <script>window.location.href = document.getElementById('accounts').href</script>
  </body>
</html>
