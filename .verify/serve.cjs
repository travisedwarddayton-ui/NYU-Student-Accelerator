const http = require('http');
const fs = require('fs');
http.createServer((req, res) => {
  if (req.url === '/test.html') {
    res.writeHead(200, {'Content-Type': 'text/html'});
    res.end(fs.readFileSync('/tmp/test.html', 'utf8'));
  } else {
    res.writeHead(404);
    res.end('not found');
  }
}).listen(9876, '0.0.0.0', () => console.log('serving on 9876'));
