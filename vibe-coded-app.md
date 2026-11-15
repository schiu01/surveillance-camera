This application is 100% vibe coded using Github-Copilot Auto mode; using the 200 credit option.

The total credits used was about 300 credits.



1st prompt (there were many subsequent prompts that enhanced the product, fixed issues...): 
<pre>
Create an application with the following requirements
Assumptions:
 - There exist multiple IP cameras that also streams audible volume.
 - the camera models currently are:
	- Reolink RLC-1212A
	- Lorex E841CAB
 - These cameras allows username and password logon
 - The cameras can be set to 4k
 - Requirements for application build:
	- Functionality
	1. continuously read from the cameras via OpenCV or any library you see fit.
		- Capture audio, if possible.
	2. perform motion detection
	3. if there is motion, send the frame for object detection via YOLO Model.
	4. If there is any person, vehicle or animal, record from last 3 seconds for next 10 seconds or till the object is not detected anymore
	5. Maintain only the last 7 days of videos. 
	6. Cron jobs can be created to remove any videos or records.
	- User Interface
	1. There is already an nginx engine linked with gunicorn.
	2. Create a web script to:
		- Create a user friendly camera surveillance interface
		- Display by date
		- Under all dates enumerate number of videos were collected
		- How many videos had persons, vehicles and other.
		- upon clicking on date, it should show thumbnail of the videos.
		- upon clicking on the thumbnail it should play the video in the highest resolution.
		- The application should stream the video to the user with any object detected bounding boxes that was captured earlier with the functionality section.
		- There should also be a live-stream from any of the camera that I can choose.
		- create an interface thats common for any surveillance camera system.
	- data storage
	1. you can use sqlite to store any data in tables
	- asyncrhonous processing
	1. between capturing of images or videos. you can store any files temporarily and have image / object detection processing later.
	2. I can setup cron jobs if required, just let me know what script run and when.
	
- build out the camera surveillance application.
		



</pre>

Subsequent additions:
- Adding of hot zones
- adding notifications
- Adding basic analytics
- update of UI
- Add UI based configuration and restart
- Fixes.
