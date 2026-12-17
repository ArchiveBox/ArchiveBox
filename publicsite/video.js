// Keep the video playable by touch and keyboard when the browser blocks autoplay.
document.querySelectorAll('.video-playback').forEach(button => {
  const video = button.querySelector('video');
  button.addEventListener('click', () => {
    if (video.paused) video.play();
    else video.pause();
  });
});
