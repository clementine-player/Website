// Command images serves artist images for Clementine's artist info pane.
//
// GET /?artist=NAME returns a JSON array of the best-matching artist's
// images, each {"url", "width", "height", "attributions"}. Clients read
// url/width/height and ignore other fields, so this shape must stay a bare
// array: Clementine releases that predate "attributions" call
// QJsonDocument::array() on it.
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"
)

const (
	deezerSearchURL = "https://api.deezer.com/search/artist"
	// MD5 of the empty string, which Deezer also uses for missing artist photos.
	deezerEmptyMD5 = "d41d8cd98f00b204e9800998ecf8427e"
)

type attribution struct {
	// Source is a stable ID for the source, e.g. "deezer".
	Source string `json:"source"`
	// Name is a display name, shown by clients that don't recognise Source.
	Name string `json:"name"`
	// URL is a link for the credit.
	URL string `json:"url,omitempty"`
	// Text is wording the source requires shown verbatim. When empty,
	// clients build the credit from Name with their own translated string.
	Text string `json:"text,omitempty"`
}

type image struct {
	URL          string        `json:"url"`
	Width        int           `json:"width"`
	Height       int           `json:"height"`
	Attributions []attribution `json:"attributions"`
}

type deezerArtist struct {
	Name          string `json:"name"`
	Fans          int    `json:"nb_fan"`
	Link          string `json:"link"`
	PictureSmall  string `json:"picture_small"`
	PictureMedium string `json:"picture_medium"`
	PictureBig    string `json:"picture_big"`
	PictureXL     string `json:"picture_xl"`
}

type deezerSearch struct {
	Data  []deezerArtist `json:"data"`
	Error *struct {
		Type    string `json:"type"`
		Message string `json:"message"`
		Code    int    `json:"code"`
	} `json:"error"`
}

var errNotFound = fmt.Errorf("not found")

type server struct {
	searchURL string
	client    *http.Client
}

func (s *server) lookup(artist string) ([]image, error) {
	resp, err := s.client.Get(s.searchURL + "?" + url.Values{"q": {artist}, "limit": {"25"}}.Encode())
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("deezer: HTTP %d", resp.StatusCode)
	}
	var result deezerSearch
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, fmt.Errorf("deezer: %v", err)
	}
	// Deezer reports errors, including quota exhaustion, as HTTP 200.
	if result.Error != nil {
		return nil, fmt.Errorf("deezer: %s (%d): %s", result.Error.Type, result.Error.Code, result.Error.Message)
	}
	if len(result.Data) == 0 {
		return nil, errNotFound
	}

	a := bestMatch(artist, result.Data)
	// Artists without a photo get a generic placeholder, identifiable by an
	// empty image hash (.../images/artist//1000x1000-...) or the MD5 of the
	// empty string (.../images/artist/d41d8cd98f00b204e9800998ecf8427e/...).
	if isPlaceholderPicture(a.PictureXL) {
		return nil, errNotFound
	}
	credit := []attribution{{Source: "deezer", Name: "Deezer", URL: a.Link}}
	var images []image
	for _, p := range []struct {
		url  string
		size int
	}{
		{a.PictureSmall, 56},
		{a.PictureMedium, 250},
		{a.PictureBig, 500},
		{a.PictureXL, 1000},
	} {
		if p.url != "" {
			images = append(images, image{URL: p.url, Width: p.size, Height: p.size, Attributions: credit})
		}
	}
	return images, nil
}

func isPlaceholderPicture(pictureURL string) bool {
	return pictureURL == "" ||
		strings.Contains(pictureURL, "/images/artist//") ||
		strings.Contains(pictureURL, "/images/artist/"+deezerEmptyMD5+"/")
}

// bestMatch picks the artist to use from Deezer's search results. Deezer
// ranks relevance before popularity, so a search for "Muse" can put an
// obscure artist with exactly that name ahead of the band. Among exact
// (case-insensitive) name matches, prefer the one with the most fans;
// otherwise fall back to Deezer's top result, which handles near-miss
// spellings like "beyonce" for "Beyoncé".
func bestMatch(query string, artists []deezerArtist) deezerArtist {
	best := -1
	for i, a := range artists {
		if strings.EqualFold(strings.TrimSpace(a.Name), strings.TrimSpace(query)) &&
			(best < 0 || a.Fans > artists[best].Fans) {
			best = i
		}
	}
	if best < 0 {
		return artists[0]
	}
	return artists[best]
}

func (s *server) ServeHTTP(rw http.ResponseWriter, r *http.Request) {
	artist := r.URL.Query().Get("artist")
	if artist == "" {
		http.Error(rw, "missing artist", http.StatusBadRequest)
		return
	}
	images, err := s.lookup(artist)
	if err == errNotFound {
		http.Error(rw, fmt.Sprintf("%s not found", artist), http.StatusNotFound)
		return
	}
	if err != nil {
		log.Printf("lookup %q: %v", artist, err)
		http.Error(rw, fmt.Sprintf("oops: %v", err), http.StatusBadGateway)
		return
	}
	rw.Header().Set("Content-Type", "application/json; charset=utf-8")
	if err := json.NewEncoder(rw).Encode(images); err != nil {
		log.Printf("writing response: %v", err)
	}
}

func main() {
	s := &server{searchURL: deezerSearchURL, client: &http.Client{Timeout: 10 * time.Second}}
	port := os.Getenv("PORT")
	if port == "" {
		port = "8080"
	}
	log.Printf("Listening on :%s", port)
	log.Fatal(http.ListenAndServe(":"+port, s))
}
